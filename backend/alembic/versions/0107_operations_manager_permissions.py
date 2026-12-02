"""Operations Manager role: view-only pharmacy stock and purchasing permissions (public schema only).

The role monitors stock and purchasing but cannot create, approve or dispense, and gets nothing that shows
prescriptions (dispensing queue) or sales value (pharmacy dashboard and reports, retail, billing).
Role checks on the other endpoints are in code; this migration only adds rows to ``role_permissions``.

Downgrade removes exactly these grants. No table or tenant data changes.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

revision = "0107"
down_revision = "0106"
branch_labels = None
depends_on = None

ROLE = "operations_manager"
PERMISSIONS = (
    "PHARMACY_INVENTORY_VIEW",
    "PHARMACY_STOCK_LEDGER_VIEW",
    "PHARMACY_QUARANTINE_VIEW",
    "PHARMACY_RECALL_VIEW",
    "PHARMACY_TRANSFER_VIEW",
    "INVENTORY_COUNT_VIEW",
    "PHARMACY_PO_VIEW",
    "PHARMACY_GRN_VIEW",
    "PHARMACY_SUPPLIER_VIEW",
    "PHARMACY_MASTER_VIEW",        # medicine catalogue (names on purchase orders / receipts)
)


def _public_ready(bind) -> bool:
    if bind.execute(text("SELECT current_schema()")).scalar() != "public":
        return False
    inspector = sa.inspect(bind)
    return inspector.has_table("permissions", schema="public") and inspector.has_table("role_permissions", schema="public")


def upgrade() -> None:
    bind = op.get_bind()
    if not _public_ready(bind):
        return
    for code in PERMISSIONS:
        bind.execute(text("""
            INSERT INTO public.role_permissions (role, permission_id)
            SELECT :role, id FROM public.permissions WHERE code = :code
            ON CONFLICT (role, permission_id) DO NOTHING
        """), {"role": ROLE, "code": code})


def downgrade() -> None:
    bind = op.get_bind()
    if not _public_ready(bind):
        return
    bind.execute(text("""
        DELETE FROM public.role_permissions
        WHERE role = :role AND permission_id IN (SELECT id FROM public.permissions WHERE code = ANY(:codes))
    """), {"role": ROLE, "codes": list(PERMISSIONS)})
