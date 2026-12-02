# CLAUDE.md — HMS development rules for Claude Code

@copilot-instructions.md

The rules in `copilot-instructions.md` (imported above) apply to every task. This file adds
the working rules for the current programme of work. Where the two disagree, this file wins.

## Current programme

- Plan and task list: `docs/IMPLEMENTATION_BACKLOG.md`. Task IDs are `A-xx` (HMS) and `B-xx` (home service).
- Architecture decisions: outbox + worker for all side effects, patient messages through the hospital's configured
  vendor (MSG91, Twilio, …; each hospital has its own account),
  a separate public/field API group for website and mobile apps, appointments as the single booking
  record for OPD, walk-in, web, app and home visits.
- **Implement only the task ID you were given.** Do not start the next task. Do not "fix while you're
  there" outside the task's scope; list such findings in your final report instead.

## How to run things

This server runs HMS **standalone (no Docker)**, next to another app (an insurance app) that uses
port 8000, nginx on port 80, and its own database on the same PostgreSQL. Never touch the other app's
processes, ports, database, nginx config or files outside `/app/HMS`.

| Thing | Value |
| --- | --- |
| PostgreSQL | native, `localhost:5432`; dev DB `hms`, test DB `hms_test`, user `hms_user` |
| Redis | native, `redis://localhost:6379/1` |
| Backend | `127.0.0.1:8100` |
| Frontend dev server | `0.0.0.0:5183`, proxying `/api` and `/ws` to 8100 |
| Config | `/app/HMS/.env` (symlinked as `backend/.env`) |

**Start here:** `scripts/hms-dev.sh status` shows what is running; `scripts/hms-dev.sh up` starts whatever
is down (PostgreSQL, Redis, backend, frontend in tmux session `hms`); `scripts/hms-dev.sh test [args]` runs
migrations and pytest against `hms_test`. Use these instead of starting servers by hand, and never start a
second backend or frontend if one is already healthy.

```bash
# backend
cd /app/HMS/backend && source .venv/bin/activate
export DATABASE_URL="$(grep '^DATABASE_URL=' .env | cut -d= -f2-)"   # Alembic reads only the env var (until A-00)
alembic upgrade head

# tests — ALWAYS against hms_test, never the dev database
TEST_DB="${DATABASE_URL%/hms}/hms_test"
DATABASE_URL="$TEST_DB" alembic upgrade head
DATABASE_URL="$TEST_DB" python -m pytest tests/ -q              # full suite; must pass before you report done
DATABASE_URL="$TEST_DB" python -m pytest tests/test_<area>.py -q  # focused run while working

# run the backend
uvicorn app.main:app --host 127.0.0.1 --port 8100 --reload

# frontend
cd /app/HMS/frontend
npm ci
npm run lint && npm test
VITE_BACKEND_TARGET=http://localhost:8100 npm run dev -- --host 0.0.0.0 --port 5183
```

Never print or commit `.env`, the integration master key file, or passwords.

**Deployment model: standalone.** This overrides the Docker/Docker Compose deployment described in
`copilot-instructions.md`. Processes run as systemd services (API, worker) behind nginx, with native
PostgreSQL and Redis. Do not add Docker as a requirement for running, testing or deploying HMS. The files in
`infra/` (docker-compose, Kubernetes) may stay in the repo as optional, but new run/deploy steps must work
without them.

## Workflow for every task

0. Before every commit or push: run `git branch --show-current` and confirm it is the task's branch.
   If it isn't, stop and ask. Never commit or push to a branch other than the one the task was started on.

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
- **Patient messages use the hospital's registered vendor templates** from the template registry (A-05, A-05b). Never build free-text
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
