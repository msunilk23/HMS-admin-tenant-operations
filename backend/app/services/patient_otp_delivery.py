"""Worker side of patient OTP sign-in (A-08): ``patient.otp_requested``.

Sends the code with the tenant's MSG91 OTP template (SMS route) exactly once, then
erases the encrypted copy. A code that has expired or was already used is not sent.
Failures are not retried: the code is short-lived and the patient can ask for a new
one. Nothing here logs the phone number or the code.
"""
from __future__ import annotations

import logging
import math
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.tenant.client_auth import PatientOtpChallenge
from app.services.notification_delivery import ResolveClient, default_resolve_client
from app.services.patient_auth import OTP_REQUESTED, decrypt_code
from app.worker.outbox_consumer import HandlerRegistry, OutboxMessage, quoted_schema

logger = logging.getLogger(__name__)


class PatientOtpDelivery:
    def __init__(self, session_factory: Optional[async_sessionmaker] = None,
                 resolve_client: ResolveClient = default_resolve_client) -> None:
        if session_factory is None:
            from app.db.engine import AsyncSessionLocal
            session_factory = AsyncSessionLocal
        self.session_factory = session_factory
        self.resolve_client = resolve_client

    def register(self, registry: HandlerRegistry) -> None:
        registry.register(OTP_REQUESTED)(self.handle)

    @asynccontextmanager
    async def _session(self, schema: str):
        async with self.session_factory() as session:
            await session.execute(text(f"SET search_path TO {quoted_schema(schema)}, public"))
            yield session

    async def handle(self, message: OutboxMessage) -> None:
        schema = message.tenant_schema
        challenge_id = uuid.UUID(str(message.payload["challenge_id"]))
        async with self._session(schema) as s:
            challenge = await s.get(PatientOtpChallenge, challenge_id, with_for_update=True)
            now = datetime.now(timezone.utc)
            if (challenge is None or challenge.code_ciphertext is None or challenge.verified_at is not None
                    or challenge.expires_at <= now):
                return
            code, phone = decrypt_code(challenge), challenge.phone
            minutes_left = max(1, math.ceil((challenge.expires_at - now).total_seconds() / 60))
            # Erase before sending: a crash after this point never sends the same code twice.
            challenge.code_ciphertext = None
            await s.commit()

        error: Optional[str] = None
        client = await self.resolve_client(schema, "sms")
        if client is None:
            error = "MSG91 SMS is not configured"
        else:
            try:
                await client.send_otp(to=phone, otp=code, expiry_minutes=minutes_left)
            except Exception as exc:          # provider errors never contain the code (MSG91Error)
                error = (type(exc).__name__ if not str(exc) else str(exc))[:200]

        async with self._session(schema) as s:
            challenge = await s.get(PatientOtpChallenge, challenge_id, with_for_update=True)
            if challenge is not None:
                if error:
                    challenge.send_error = error
                else:
                    challenge.sent_at = datetime.now(timezone.utc)
                await s.commit()
        if error:
            logger.warning("patient OTP %s not sent: %s", challenge_id, error)
        else:
            logger.info("patient OTP %s sent", challenge_id)
