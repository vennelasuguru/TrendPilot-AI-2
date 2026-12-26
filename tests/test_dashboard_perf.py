"""
Dashboard loading performance tests.

These tests use the real local SQLite database (trendpilot.db) to measure
how long /api/dashboard and the in-process dashboard cache take. They bypass
the PostgreSQL conftest fixture (no_postgres_fixture) and patch auth so they
can call the route handlers directly.
"""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers – let tests run against real SQLite without PostgreSQL conftest
# ---------------------------------------------------------------------------
pytest_mark = pytest.mark.no_postgres_fixture


@pytest.mark.no_postgres_fixture
class DashboardCacheTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # Full-suite runs use a disposable local data directory with PostgreSQL
        # intentionally disabled for these cache-only checks.
        import app
        import sqlite3
        cls.app = app
        cls.original_use_postgres = app.USE_POSTGRES
        cls.original_connect = app.connect
        # Force this test class to use the local SQLite database.
        app.USE_POSTGRES = False
        def local_sqlite_connect():
            conn = sqlite3.connect(
                str(app.DB),
                timeout=60,
                isolation_level="DEFERRED",
                factory=app.SQLiteConnection,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=60000")
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        app.connect = local_sqlite_connect
        app.media_storage.configure(app.connect, False)
        app.init_db()
    @classmethod
    def tearDownClass(cls):
        app = cls.app
        app.connect = cls.original_connect
        app.USE_POSTGRES = cls.original_use_postgres
        app.media_storage.configure(app.connect, app.USE_POSTGRES)

    def _make_user(self, user_id="test-perf-user"):
        return {
            "user_id": user_id,
            "active_account_id": user_id,
            "csrf_token": "test-csrf",
        }

    # ------------------------------------------------------------------
    # 1. In-process dashboard trends cache serves within 5 ms on second call
    # ------------------------------------------------------------------
    def test_dashboard_trends_cache_hit_is_fast(self):
        import app

        # Warm the cache with a first call
        t0 = time.perf_counter()
        trends1 = app._dashboard_trends()
        first_ms = (time.perf_counter() - t0) * 1000

        # Second call should hit the in-process cache
        t1 = time.perf_counter()
        trends2 = app._dashboard_trends()
        second_ms = (time.perf_counter() - t1) * 1000

        self.assertEqual(trends1, trends2)
        self.assertLess(second_ms, 5,
            f"Cache hit took {second_ms:.1f} ms; expected < 5 ms")
        print(f"\n[BEFORE] _dashboard_trends() first={first_ms:.1f}ms second={second_ms:.2f}ms")

    # ------------------------------------------------------------------
    # 2. _read_insights_cache returns quickly for a known account (miss or hit)
    # ------------------------------------------------------------------
    def test_read_insights_cache_is_fast(self):
        import app

        t0 = time.perf_counter()
        result = app._read_insights_cache("trend_postal_perf_test", 30)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        # Should be a 3-tuple
        self.assertEqual(len(result), 3)
        self.assertLess(elapsed_ms, 50,
            f"_read_insights_cache took {elapsed_ms:.1f} ms; expected < 50 ms")
        print(f"\n[PERF] _read_insights_cache: {elapsed_ms:.2f}ms")

    # ------------------------------------------------------------------
    # 3. Dashboard memory cache (new): second call within TTL returns cached dict
    # ------------------------------------------------------------------
    def test_dashboard_memory_cache_returns_cached_result(self):
        import app

        user_id = "cache-test-user-999"
        # Seed the cache directly
        fake_payload = {"posts": [], "counts": {}, "trends": [], "cached": False}
        app._dashboard_memory_cache[user_id] = {
            "expires_at": time.monotonic() + 30,
            "payload": fake_payload,
        }

        t0 = time.perf_counter()
        cached = app._get_dashboard_cache(user_id)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        self.assertIsNotNone(cached)
        self.assertEqual(cached, fake_payload)
        self.assertLess(elapsed_ms, 1,
            f"Memory cache hit took {elapsed_ms:.2f} ms; expected < 1 ms")
        print(f"\n[AFTER] Dashboard memory cache hit: {elapsed_ms:.3f}ms")
        # Cleanup
        app._dashboard_memory_cache.pop(user_id, None)

    # ------------------------------------------------------------------
    # 4. Dashboard memory cache expires correctly
    # ------------------------------------------------------------------
    def test_dashboard_memory_cache_expires(self):
        import app

        user_id = "expire-test-user-888"
        fake_payload = {"posts": [], "cached": False}
        # Already expired
        app._dashboard_memory_cache[user_id] = {
            "expires_at": time.monotonic() - 1,
            "payload": fake_payload,
        }

        cached = app._get_dashboard_cache(user_id)
        self.assertIsNone(cached)
        # Should have been evicted
        self.assertNotIn(user_id, app._dashboard_memory_cache)

    # ------------------------------------------------------------------
    # 5. _write_dashboard_cache stores and _get_dashboard_cache retrieves
    # ------------------------------------------------------------------
    def test_dashboard_cache_write_and_read(self):
        import app

        user_id = "write-test-user-777"
        payload = {"posts": [{"id": 1}], "counts": {"total": 1}, "cached": False}

        app._write_dashboard_cache(user_id, payload)
        cached = app._get_dashboard_cache(user_id)

        self.assertIsNotNone(cached)
        self.assertEqual(cached["posts"], payload["posts"])
        self.assertEqual(cached["counts"], payload["counts"])
        # Cleanup
        app._dashboard_memory_cache.pop(user_id, None)

    def test_dashboard_cache_invalidation_clears_all_accounts_for_owner(self):
        import app

        app._write_dashboard_cache("cache-invalidation-owner:account-one", {"posts": []})
        app._write_dashboard_cache("cache-invalidation-owner:account-two", {"posts": []})
        app._write_dashboard_cache("other-owner:account-one", {"posts": []})

        app._invalidate_dashboard_cache("cache-invalidation-owner")

        self.assertIsNone(app._get_dashboard_cache("cache-invalidation-owner:account-one"))
        self.assertIsNone(app._get_dashboard_cache("cache-invalidation-owner:account-two"))
        self.assertIsNotNone(app._get_dashboard_cache("other-owner:account-one"))
        app._dashboard_memory_cache.pop("other-owner:account-one", None)


@pytest.mark.no_postgres_fixture
class InsightsCacheFreshnessTests(unittest.TestCase):

    def test_insights_cache_ttl_constant_is_15_minutes(self):
        import app
        from datetime import timedelta
        self.assertEqual(app.INSIGHTS_CACHE_TTL, timedelta(minutes=15))

    def test_dashboard_memory_cache_ttl_is_30_seconds(self):
        import app
        self.assertEqual(app.DASHBOARD_MEMORY_CACHE_TTL, 30)
