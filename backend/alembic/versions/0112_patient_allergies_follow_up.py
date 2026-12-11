"""A-17: structured patient allergies, free follow-up rules, hospital settings (tenant schemas only).

* ``patient_allergies``: allergen, type (drug|food|other), reaction, severity, recorded_by; one active row per
  patient and allergen (case-insensitive).
* Existing free-text ``vitals.allergies`` is copied where it is a list: split on comma, semicolon or new line;
  "nil", "none", "NKA"… and long sentences are skipped. Copied rows have type ``other``, severity ``unknown`` and
  ``source = 'vitals'`` so staff can review them. The vitals text itself is kept.
* ``doctors.free_follow_up_days`` (default 7) and ``free_follow_up_visits`` (default 1), matching the "free within
  7 days" rule reception applied by hand until now.
* ``visits.follow_up_of_visit_id``; visits whose bill was a waived follow-up are linked to the patient's previous
  non-follow-up visit with the same doctor, so they count against that visit's free follow-ups.
* ``hospital_settings`` (key/value).

Downgrade drops all of it (copied allergies included; the vitals text was never changed).
"""
from __future__ import annotations

import re
import uuid

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0112"
down_revision = "0111"
branch_labels = None
depends_on = None

NONE_WORDS = {"nil", "none", "no", "na", "n/a", "nka", "nkda", "no known allergies", "no known allergy",
              "no known drug allergies", "not known", "nil known", "-", "--"}
MAX_WORDS = 6


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name, schema=_schema(bind))


def _uuid(name: str, nullable: bool = True, **kw) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable, **kw)


def split_allergy_text(value: str | None) -> list[str]:
    """Allergen names from a free-text list; [] when the text is not a simple list."""
    out: list[str] = []
    for part in re.split(r"[,;\n]+", value or ""):
        item = part.strip().strip(".").strip()
        if not item or item.lower() in NONE_WORDS or len(item) > 100 or len(item.split()) > MAX_WORDS:
            continue
        if item.lower() not in {o.lower() for o in out}:
            out.append(item)
    return out


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind, "patient_allergies"):
        return
    op.create_table(
        "patient_allergies",
        _uuid("id", primary_key=True, nullable=False),
        _uuid("patient_id", nullable=False),
        sa.Column("allergen", sa.String(200), nullable=False),
        sa.Column("allergy_type", sa.String(10), nullable=False, server_default="other"),
        sa.Column("reaction", sa.Text(), nullable=True),
        sa.Column("severity", sa.String(10), nullable=False, server_default="unknown"),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        _uuid("recorded_by"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        _uuid("inactivated_by"),
        sa.Column("inactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("inactivation_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["patient_id"], ["patients.id"]),
        sa.CheckConstraint("allergy_type IN ('drug', 'food', 'other')", name="ck_patient_allergies_type"),
        sa.CheckConstraint("severity IN ('mild', 'moderate', 'severe', 'unknown')",
                           name="ck_patient_allergies_severity"),
    )
    op.create_index("ix_patient_allergies_patient_id", "patient_allergies", ["patient_id"])
    op.create_index("uq_patient_allergies_active", "patient_allergies", ["patient_id", sa.text("lower(allergen)")],
                    unique=True, postgresql_where=sa.text("is_active"))

    op.create_table(
        "hospital_settings",
        sa.Column("key", sa.String(80), primary_key=True),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        _uuid("updated_by"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.add_column("doctors", sa.Column("free_follow_up_days", sa.Integer(), nullable=False, server_default="7"))
    op.add_column("doctors", sa.Column("free_follow_up_visits", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("visits", _uuid("follow_up_of_visit_id"))
    op.create_foreign_key("fk_visits_follow_up_of", "visits", "visits", ["follow_up_of_visit_id"], ["id"])
    op.create_index("ix_visits_follow_up_of_visit_id", "visits", ["follow_up_of_visit_id"])

    # Copy free-text allergies from vitals (newest first, one active row per allergen).
    rows = bind.execute(sa.text(
        "SELECT v.patient_id, vt.allergies, vt.recorded_by_user_id FROM vitals vt JOIN visits v ON v.id = vt.visit_id "
        "WHERE vt.allergies IS NOT NULL AND btrim(vt.allergies) <> '' AND coalesce(vt.known_no_allergies, false) = false "
        "ORDER BY vt.recorded_at DESC")).fetchall()
    seen: set[tuple] = set()
    insert = sa.text(
        "INSERT INTO patient_allergies (id, patient_id, allergen, allergy_type, severity, source, recorded_by) "
        "VALUES (:id, :patient_id, :allergen, 'other', 'unknown', 'vitals', :recorded_by)")
    for patient_id, text_value, recorded_by in rows:
        for allergen in split_allergy_text(text_value):
            key = (patient_id, allergen.lower())
            if key in seen:
                continue
            seen.add(key)
            bind.execute(insert, {"id": uuid.uuid4(), "patient_id": patient_id, "allergen": allergen[:200],
                                  "recorded_by": recorded_by})

    # Link earlier waived follow-ups to the visit they followed.
    bind.execute(sa.text("""
        UPDATE visits f SET follow_up_of_visit_id = (
            SELECT p.id FROM visits p
            WHERE p.patient_id = f.patient_id AND p.doctor_id = f.doctor_id AND p.created_at < f.created_at
              AND NOT EXISTS (SELECT 1 FROM invoices pi WHERE pi.visit_id = p.id AND pi.payment_method = 'follow_up')
            ORDER BY p.created_at DESC LIMIT 1)
        WHERE f.doctor_id IS NOT NULL
          AND EXISTS (SELECT 1 FROM invoices i WHERE i.visit_id = f.id AND i.payment_method = 'follow_up')
    """))


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind, "patient_allergies"):
        return
    op.drop_index("ix_visits_follow_up_of_visit_id", table_name="visits")
    op.drop_constraint("fk_visits_follow_up_of", "visits", type_="foreignkey")
    op.drop_column("visits", "follow_up_of_visit_id")
    op.drop_column("doctors", "free_follow_up_visits")
    op.drop_column("doctors", "free_follow_up_days")
    op.drop_table("hospital_settings")
    op.drop_index("uq_patient_allergies_active", table_name="patient_allergies")
    op.drop_index("ix_patient_allergies_patient_id", table_name="patient_allergies")
    op.drop_table("patient_allergies")
