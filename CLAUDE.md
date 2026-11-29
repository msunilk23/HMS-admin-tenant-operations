# CLAUDE.md — HMS development rules for Claude Code

@copilot-instructions.md

The rules in `copilot-instructions.md` (imported above) apply to every task. This file adds
the working rules for the current programme of work. Where the two disagree, this file wins.

## Current programme

- Plan and task list: `docs/IMPLEMENTATION_BACKLOG.md`. Task IDs are `A-xx` (HMS) and `B-xx` (home service).
- Architecture decisions: outbox + worker for all side effects, MSG91 for all patient messages,
  a separate public/field API group for website and mobile apps, appointments as the single booking
  record for OPD, walk-in, web, app and home visits.
- **Implement only the task ID you were given.** Do not start the next task. Do not "fix while you're
  there" outside the task's scope; list such findings in your final report instead.

## How to run things

```bash
# backend
cd backend
pip install -r requirements.txt
alembic upgrade head
pytest tests/ -q                      # full suite; must pass before you report done
pytest tests/test_<area>.py -q        # focused run while working

# frontend
cd frontend
npm ci
npm run lint && npm test

# full stack
cd infra && docker compose up -d
```

## Workflow for every task

1. Read the task in `docs/IMPLEMENTATION_BACKLOG.md`, including "Depends on" and "Out of scope".
2. Inspect the current code that the task touches. Confirm what exists before changing anything.
3. Write the tests listed in the acceptance criteria first; run them and see them fail.
4. Implement the smallest change that makes them pass. Keep existing APIs backward compatible unless
   the task says otherwise.
5. Run the full backend suite (and frontend tests if you touched `frontend/`).
6. Stop and report: files changed, migrations added, tests added, anything you noticed but did not change.

## Non-negotiable rules

- **Schema changes only through Alembic.** One migration per task, reversible where possible, applied to
  every tenant schema. Never add DDL to `init_db()` or `scripts/ensure_schema.py`.
- **Side effects go through the outbox.** Any change that should notify a patient, update the CRM, or
  trigger a job writes an `outbox_events` row inside the same transaction (`emit_event()`, task A-03).
  Never call MSG91, Zoho, or other external APIs directly from a request handler.
- **No blocking I/O in async handlers.** No synchronous HTTP clients (e.g. the Twilio client) inside
  `async def` routes.
- **Patient messages use MSG91 templates** from the template registry (task A-05). Never build free-text
  message bodies for patients.
- **Public and field APIs are separate.** Website and mobile apps call `/api/public/v1/...` and
  `/api/field/v1/...` with patient or field-staff tokens. They must never be able to call `/api/v1` staff
  endpoints. Every public endpoint has rate limiting.
- **Time:** store UTC (`timestamptz`); convert using the tenant timezone (`tenant_timezone()`), never
  `date.today()` or a hard-coded IST offset in new code.
- **Money:** `Decimal` / `Numeric(12, 2)`; never `float` in new billing code.
- **Booking concurrency:** keep the PostgreSQL row lock on the schedule row in the same transaction as the
  capacity check. In-process `asyncio.Lock` is not a substitute.
- **Sensitive data:** never log or print patient names, phone numbers, Aadhaar, OTPs, tokens or secrets.
  Aadhaar is optional and stored encrypted. Do not paste real patient data into prompts, fixtures or tests.
- **Tenant isolation:** every new table lives in the tenant schema unless it is platform-level; every new
  endpoint derives tenant from the verified token, never from client input.
- **Tests:** every behaviour change has a test. Concurrency-sensitive code (booking, token allocation,
  stock, billing totals) gets a concurrency test on PostgreSQL, not only SQLite.

## High-risk areas — always flag for human review

Mention in your report when a task touches any of these:
booking and slot capacity, token allocation, billing totals and GST, payments and refunds, stock and
dispensing, authentication and tokens, tenant middleware, WebSocket access, migrations that move or
delete data, patient merge or import.

## Definition of done

- Acceptance criteria in the backlog are all met and covered by tests.
- Full backend suite green; no new skipped tests.
- Alembic: single head; `alembic upgrade head` works on a fresh database and on staging data.
- API changes reflected in `docs/API.md`; new statuses in `docs/STATE_DIAGRAMS.md`.
- Final report lists: changes, migrations, tests, risks, and follow-ups outside scope.
