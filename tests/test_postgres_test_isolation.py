import os
import unittest
from unittest.mock import patch

import pytest

import app
from conftest import _test_database_url


@pytest.mark.no_postgres_fixture
class PostgreSQLTestIsolationTests(unittest.TestCase):
    def test_requires_an_explicit_test_database_url(self):
        with patch.dict(os.environ, {"TRENDPILOT_TEST_DATABASE_URL": ""}):
            with self.assertRaises(pytest.fail.Exception):
                _test_database_url()

    def test_rejects_neon_even_when_named_as_a_test_database(self):
        test_url = "postgresql://user:password@ep-test.neon.tech/trendpilot_test"
        with patch.object(app, "DATABASE_URL", "postgresql://prod.invalid/neondb"), \
                patch.dict(os.environ, {"TRENDPILOT_TEST_DATABASE_URL": test_url}):
            with self.assertRaises(pytest.fail.Exception):
                _test_database_url()

    def test_accepts_only_explicit_local_postgresql_test_database(self):
        test_url = "postgresql://test_user:test_password@localhost/trendpilot_test"
        with patch.object(app, "DATABASE_URL", "postgresql://prod.invalid/neondb"), \
                patch.dict(os.environ, {"TRENDPILOT_TEST_DATABASE_URL": test_url}):
            self.assertEqual(_test_database_url(), test_url)


if __name__ == "__main__":
    unittest.main()
