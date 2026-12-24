"""Fail-closed PostgreSQL isolation for the application test suite.

Tests never inherit DATABASE_URL from .env. They require an explicitly named,
local test database and run each test in its own disposable PostgreSQL schema.
"""

from __future__ import annotations

import ipaddress
import os
import re
import uuid
from urllib.parse import unquote, urlsplit

import pytest

import app


def _test_database_url() -> str:
    value = os.getenv("TRENDPILOT_TEST_DATABASE_URL", "").strip()
    if not value:
        pytest.fail(
            "Set TRENDPILOT_TEST_DATABASE_URL to a dedicated local PostgreSQL "
            "database whose name includes 'test'. Tests will not use DATABASE_URL."
        )
    parsed = urlsplit(value)
    host = (parsed.hostname or "").casefold()
    database = unquote(parsed.path.lstrip("/")).casefold()
    allowed_hosts = {"localhost", "127.0.0.1", "::1", "postgres", "host.docker.internal"}
    is_private_ip = False
    try:
        is_private_ip = ipaddress.ip_address(host).is_loopback or ipaddress.ip_address(host).is_private
    except ValueError:
        pass
    if (parsed.scheme not in ("postgres", "postgresql")
            or not database or "test" not in database
            or (host not in allowed_hosts and not is_private_ip)
            or host.endswith(".neon.tech")
            or value == app.DATABASE_URL):
        pytest.fail(
            "TRENDPILOT_TEST_DATABASE_URL must point to a dedicated local PostgreSQL "
            "database (not Neon/production) with 'test' in its database name."
        )
    return value


@pytest.fixture(autouse=True)
def isolated_postgres_schema(request):
    """Give every test a private schema, safe under pytest-xdist as well."""
    if request.node.get_closest_marker("no_postgres_fixture"):
        yield
        return
    database_url = _test_database_url()
    schema = f"tp_test_{uuid.uuid4().hex}"
    original_url = app.DATABASE_URL
    original_postgres_mode = app.USE_POSTGRES
    original_connect = app.connect

    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(database_url, connect_timeout=5) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')

    def test_connect():
        raw = psycopg.connect(database_url, connect_timeout=10, row_factory=dict_row)
        # Schema names are generated from a fixed prefix and UUID hex only.
        raw.execute(f'SET search_path TO "{schema}"')
        return app.PostgresConnection(raw)

    app.DATABASE_URL = database_url
    app.USE_POSTGRES = True
    app.connect = test_connect
    app.media_storage.configure(test_connect, True)
    with app._dashboard_memory_cache_lock:
        app._dashboard_memory_cache.clear()
    with app._dashboard_trends_cache_lock:
        app._dashboard_trends_cache.update(expires_at=0.0, database_key=None, trends=[])
    try:
        yield
    finally:
        with app._dashboard_memory_cache_lock:
            app._dashboard_memory_cache.clear()
        with psycopg.connect(database_url, connect_timeout=10) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        app.DATABASE_URL = original_url
        app.USE_POSTGRES = original_postgres_mode
        app.connect = original_connect
        app.media_storage.configure(original_connect, original_postgres_mode)
