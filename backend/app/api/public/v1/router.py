"""Router for ``/api/public/v1``. Every endpoint here is unauthenticated or uses
patient/link tokens, never staff JWTs, and must be rate limited."""
from fastapi import APIRouter

from app.api.public.v1.documents import router as documents_router

public_router = APIRouter()
public_router.include_router(documents_router, tags=["public"])
