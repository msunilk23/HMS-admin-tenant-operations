"""Test-database guard (A-00).

The test suite creates and drops schemas, tenants and users. It must never run
against a development or production database, so the target database is taken
only from the environment and its name must end in ``_test``.
"""
from collections.abc import Mapping

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

TEST_DB_SUFFIX = "_test"

_HOW_TO = (
    "Set TEST_DATABASE_URL to a dedicated test database whose name ends in '_test', e.g.\n"
    "  TEST_DATABASE_URL=postgresql+asyncpg://<user>:<password>@localhost:5432/hms_test pytest tests/ -q"
)


class TestDatabaseRefused(RuntimeError):
    """Raised when the configured database is not a dedicated test database."""

    __test__ = False  # not a pytest test class


def resolve_test_database_url(environ: Mapping[str, str]) -> str:
    """Return the database URL tests may use, or raise ``TestDatabaseRefused``.

    ``TEST_DATABASE_URL`` wins; otherwise an explicit ``DATABASE_URL`` environment
    variable is accepted. The app's ``.env`` file is deliberately never consulted.
    The error message names the database but never echoes credentials.
    """
    source = "TEST_DATABASE_URL" if environ.get("TEST_DATABASE_URL") else "DATABASE_URL"
    url = environ.get(source)
    if not url:
        raise TestDatabaseRefused(
            "Refusing to run tests: no test database configured (TEST_DATABASE_URL is not set).\n" + _HOW_TO
        )
    try:
        database = make_url(url).database or ""
    except ArgumentError:
        raise TestDatabaseRefused(f"Refusing to run tests: {source} is not a valid database URL.\n" + _HOW_TO) from None
    if not database.endswith(TEST_DB_SUFFIX):
        raise TestDatabaseRefused(
            f"Refusing to run tests against database '{database}' (from {source}): "
            f"the test database name must end in '{TEST_DB_SUFFIX}'.\n" + _HOW_TO
        )
    return url
