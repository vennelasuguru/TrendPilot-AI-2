import os
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import app


class DeploymentConfigurationTests(unittest.TestCase):
    def test_neon_url_without_query_gets_tls_required(self):
        url = app.normalize_database_url(
            "postgresql://user:password@ep-example.us-east-2.aws.neon.tech/db"
        )

        self.assertEqual(
            parse_qs(urlsplit(url).query),
            {"sslmode": ["require"]},
        )

    def test_neon_url_preserves_existing_ssl_and_other_options(self):
        original = (
            "postgresql://user:password@ep-example.us-east-2.aws.neon.tech/db"
            "?sslmode=verify-full&channel_binding=require"
        )

        self.assertEqual(app.normalize_database_url(original), original)

    def test_non_postgres_url_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "PostgreSQL URL"):
            app.normalize_database_url("mysql://user:password@localhost/db")

    def test_render_requires_database_url_instead_of_silent_sqlite_fallback(self):
        with patch.dict(os.environ, {"RENDER": "true"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL must be configured on Render"):
                app.normalize_database_url("")

    def test_empty_url_remains_local_sqlite_configuration(self):
        with patch.dict(os.environ, {"RENDER": "false"}, clear=False):
            self.assertEqual(app.normalize_database_url(""), "")

    def test_postgres_query_adapter_escapes_literal_percent_signs(self):
        raw = Mock()
        connection = app.PostgresConnection(raw)

        connection.execute(
            "UPDATE reel_suggestions SET provider='local' "
            "WHERE provider LIKE '%Google Flow%' AND owner_user_id=?",
            ("owner",),
        )

        raw.execute.assert_called_once_with(
            "UPDATE reel_suggestions SET provider='local' "
            "WHERE provider LIKE '%%Google Flow%%' AND owner_user_id=%s",
            ("owner",),
        )

    def test_postgres_query_adapter_keeps_percent_like_pattern_in_parameter(self):
        raw = Mock()
        connection = app.PostgresConnection(raw)

        connection.execute(
            "UPDATE reel_suggestions SET provider=? WHERE provider LIKE ?",
            ("local_motion_graphics", "%Google Flow%"),
        )

        raw.execute.assert_called_once_with(
            "UPDATE reel_suggestions SET provider=%s WHERE provider LIKE %s",
            ("local_motion_graphics", "%Google Flow%"),
        )


if __name__ == "__main__":
    unittest.main()
