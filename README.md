# Hospital Management System — OPD

Production-ready multi-tenant OPD management system built with FastAPI, React, and PostgreSQL.

## Quick Start — standalone (primary)

HMS runs natively: PostgreSQL and Redis on the host, the API under uvicorn, the
React app from the Vite dev server. Docker is optional (see below).

### Prerequisites
- Python 3.12+, Node.js 22+
- PostgreSQL 16 (native) with a dev database and a separate test database whose
  name ends in `_test`, e.g. `hms` and `hms_test`, owned by an app user (e.g. `hms_user`)
- Redis 7 (native)

### 1. Configure

```bash
cp .env.example .env          # app settings only — edit SECRET_KEY and DATABASE_URL
ln -sf ../.env backend/.env   # the backend, Alembic and the seed read backend/.env
```

`.env` must contain only the keys listed in `.env.example`; the settings loader
rejects unknown keys. Never commit `.env`.

### 2. Backend: install, migrate, seed

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
alembic upgrade head          # URL comes from DATABASE_URL in .env (or the environment)
python -m app.scripts.seed    # first tenant, its admin, the super admin, demo pharmacy data
```

The seed creates the `shankar` tenant schema, migrates it to head, then seeds it.
It is safe to re-run: nothing is duplicated and existing passwords are left alone.
It prints a generated temporary password once, only for users it has just created,
and only after they are committed. Each must be changed at first login.

### 3. Run the API

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8100 --reload
```

API docs: http://127.0.0.1:8100/api/docs

Run the background worker as a separate process (outbox events and periodic jobs such as
patient-route expiry; the API starts no background loops):

```bash
python -m app.worker            # add --once to run a single cycle and exit
```

On the server it runs as the systemd unit `infra/systemd/hms-worker.service`.
`scripts/hms-dev.sh up` starts it in the `worker` tmux window.

### 4. Run the frontend

```bash
cd frontend
npm ci
VITE_BACKEND_TARGET=http://localhost:8100 npm run dev -- --host 0.0.0.0 --port 5183
```

The dev server proxies `/api` and `/ws` to `VITE_BACKEND_TARGET`.

### 5. Run the tests

Tests never use the database in `.env`. Give them a dedicated test database
whose name ends in `_test`; any other database is refused before tests start.

```bash
cd backend && source .venv/bin/activate
export TEST_DATABASE_URL=postgresql+asyncpg://hms_user:<password>@localhost:5432/hms_test
DATABASE_URL="$TEST_DATABASE_URL" alembic upgrade head   # migrate the test database
pytest tests/ -q
```

## Optional: Docker Compose

```bash
cp .env.example .env                  # app settings (loaded into the backend container)
cp infra/.env.example infra/.env      # Compose-only: Postgres/pgAdmin credentials, host ports, key file
docker compose -f infra/docker-compose.yml up -d
docker compose -f infra/docker-compose.yml exec backend alembic upgrade head
docker compose -f infra/docker-compose.yml exec backend python -m app.scripts.seed
```

| Service | URL |
|---------|-----|
| Frontend | http://localhost:5173 |
| Backend API | http://localhost:8000 |
| API Docs (Swagger) | http://localhost:8000/api/docs |
| pgAdmin | http://localhost:5050 |

### Task 7 browser verification

The controlled ICD-10 and medicine workflow uses an isolated PostgreSQL
tenant fixture and the real backend master-data APIs. It does not depend on
development seed records.

```bash
cd frontend
npm ci
npx playwright install chromium
npm run e2e
```

The fixture is created by `backend/tests/e2e_seed_task7.py` and cleaned up by
Playwright global teardown. CI (`.github/workflows/ci.yml`) runs this suite with the
backend and frontend checks on every pull request and push to `main`.
```

---

## Project Structure

```
hospital-management-system/
├── backend/          FastAPI application
├── frontend/         React + Vite application
├── infra/            Docker Compose + Nginx + K8s manifests
├── PLAN.md           Full implementation plan
├── infra/.env.example  Optional Docker Compose variables
└── .env.example      App settings template (standalone)
```

See [PLAN.md](./PLAN.md) for the complete architecture, database schema design, WebSocket events, and implementation phase roadmap.

Release documentation:

- [API contract](./docs/API.md)
- [OPD workflow](./docs/OPD_WORKFLOW.md)
- [State diagrams](./docs/STATE_DIAGRAMS.md)
- [RBAC matrix](./docs/RBAC_MATRIX.md)
- [Tenant architecture](./docs/TENANT_ARCHITECTURE.md)
- [Deployment runbook](./docs/DEPLOYMENT.md)
- [Data model](./docs/DATA_MODEL.md)

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2 (async), Alembic |
| Frontend | React 18, Vite, TypeScript, shadcn/ui, Tailwind CSS |
| Database | PostgreSQL 16 (schema-per-tenant) |
| Cache | Redis 7 (pub/sub for WebSocket scaling) |
| Deployment | Standalone (systemd + nginx, native PostgreSQL/Redis); Docker Compose optional |
