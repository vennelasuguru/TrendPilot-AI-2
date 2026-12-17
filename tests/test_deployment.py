import os
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import app


class DeploymentConfigurationTests(unittest.TestCase):
    def test_render_backend_builds_the_existing_backend_directory(self):
        root = Path(__file__).resolve().parents[1]
        blueprint = (root / "render.yaml").read_text(encoding="utf-8")

        self.assertIn("name: TrendPilot-AI-2", blueprint)
        self.assertIn("rootDir: backend", blueprint)
        self.assertIn("buildCommand: pip install -r requirements.txt", blueprint)
        self.assertIn("startCommand: uvicorn app:app --host 0.0.0.0 --port $PORT", blueprint)
        self.assertIn("healthCheckPath: /api/health", blueprint)
        self.assertIn('value: "false"', blueprint)
        for required_secret in (
            "DATABASE_URL", "AI_API_KEY", "CLOUDFLARE_ACCOUNT_ID",
            "CLOUDFLARE_API_TOKEN", "TOKEN_ENCRYPTION_KEY", "META_APP_ID",
            "META_APP_SECRET", "META_LOGIN_CONFIG_ID",
        ):
            with self.subTest(secret=required_secret):
                self.assertIn(f"key: {required_secret}\n        sync: false", blueprint)

    def test_vercel_rewrites_use_this_projects_render_service(self):
        root = Path(__file__).resolve().parents[1]
        destination = "https://trendpilot-ai-2-gexk.onrender.com/$1"
        for config_path in (root / "vercel.json", root / "frontend" / "vercel.json"):
            with self.subTest(config=str(config_path.relative_to(root))):
                config = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(config["rewrites"][0]["destination"], destination)

    def test_instagram_oauth_starts_and_returns_through_vercel_proxy(self):
        root = Path(__file__).resolve().parents[1]
        callback_url = "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
        frontend = (root / "frontend" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('api("/api/auth/instagram-start")', frontend)
        self.assertNotIn("trendpilot-ai-2-frontend.vercel.app/auth/instagram", frontend)

        import authentication
        import app
        with patch.dict(os.environ, {"INSTAGRAM_REDIRECT_URI": callback_url}):
            self.assertEqual(authentication.oauth_redirect_uri(), callback_url)
            self.assertEqual(
                app.instagram_oauth_start_url(),
                {"url": "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram"},
            )

        for config_path in (root / "vercel.json", root / "frontend" / "vercel.json"):
            config = json.loads(config_path.read_text(encoding="utf-8"))
            rewrite = config["rewrites"][0]
            self.assertEqual(rewrite["source"], "/(.*)")
            self.assertEqual(
                rewrite["destination"],
                "https://trendpilot-ai-2-gexk.onrender.com/$1",
            )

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
