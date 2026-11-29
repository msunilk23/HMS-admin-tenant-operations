import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.kiosk_devices import KIOSK_GRANTABLE_CHANNELS


class KioskDeviceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    allowed_channels: list[str] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value

    @field_validator("allowed_channels")
    @classmethod
    def _grantable_only(cls, value: list[str]) -> list[str]:
        not_allowed = sorted(set(value) - KIOSK_GRANTABLE_CHANNELS)
        if not_allowed:
            raise ValueError(
                f"channels not grantable to a kiosk device: {not_allowed}; "
                f"allowed: {sorted(KIOSK_GRANTABLE_CHANNELS)}"
            )
        return sorted(set(value))


class KioskDeviceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    allowed_channels: list[str]
    is_active: bool
    created_at: datetime
    last_seen_at: datetime | None
    revoked_at: datetime | None


class KioskDeviceCreated(KioskDeviceRead):
    """Returned once, on creation. The credential is never retrievable again."""

    credential: str
    pos_url_path: str  # frontend pairing link; the credential is in the #fragment, never sent to the server
