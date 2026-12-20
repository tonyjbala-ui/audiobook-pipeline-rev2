"""Shared DATABASE_URL lookup for Postgres-backed tests (#143).

Tests must never fall back to a default DSN on 127.0.0.1:5432 because
fixtures run schema setup and TRUNCATE tables.
"""

from __future__ import annotations

import os

import pytest

UNSET_REASON = (
    "DATABASE_URL is not set; refusing to default to Postgres on 5432 (#143)"
)


def configured_database_url() -> str | None:
    """Return the explicit test DATABASE_URL, or None when unset/blank."""
    value = os.environ.get("DATABASE_URL", "").strip()
    return value or None


def require_test_database_url() -> str:
    """Return DATABASE_URL or skip the test before any DB connection."""
    dsn = configured_database_url()
    if dsn is None:
        pytest.skip(UNSET_REASON)
    return dsn
