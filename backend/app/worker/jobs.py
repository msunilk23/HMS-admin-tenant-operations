"""Periodic jobs run by the worker (A-04)."""
from app.services.routing_expiry_worker import EXPIRY_INTERVAL_SECONDS, expire_all_tenant_routes
from app.worker.scheduler import PeriodicJob


def default_jobs() -> list[PeriodicJob]:
    return [
        # PF-1 patient-route step expiry; previously a loop in the API lifespan.
        # expire_all_tenant_routes iterates the active tenants itself.
        PeriodicJob(name="routing_expiry", interval_seconds=EXPIRY_INTERVAL_SECONDS, func=expire_all_tenant_routes),
    ]
