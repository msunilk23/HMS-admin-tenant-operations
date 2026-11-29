"""A-01: per-tenant kiosk device credentials for public WebSocket channels."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None

_TABLE = "kiosk_devices"


def _is_tenant(bind) -> bool:
    return bind.execute(sa.text("SELECT current_schema()")).scalar() != "public"


def _has_table(bind) -> bool:
    schema = bind.execute(sa.text("SELECT current_schema()")).scalar()
    return sa.inspect(bind).has_table(_TABLE, schema=schema)


def upgrade() -> None:
    bind = op.get_bind()
    if not _is_tenant(bind) or _has_table(bind):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("secret_hash", sa.String(64), nullable=False),
        sa.Column("allowed_channels", sa.JSON(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not _is_tenant(bind) or not _has_table(bind):
        return
    op.drop_table(_TABLE)
