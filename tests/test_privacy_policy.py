import unittest
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app


@pytest.mark.no_postgres_fixture
class PrivacyPolicyPageTests(unittest.TestCase):
    """The privacy policy must stay public, responsive, and factually tied to this codebase."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.app)

    def page_text(self):
        return (app.STATIC / "privacy-policy.html").read_text(encoding="utf-8")

    def test_privacy_policy_route_is_public_and_returns_html(self):
        response = self.client.get("/privacy-policy")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("Privacy Policy", response.text)

    def test_route_reads_the_static_privacy_page(self):
        self.assertEqual(
            self.client.get("/privacy-policy").text.strip(),
            self.page_text().strip(),
        )

    def test_page_is_responsive_and_uses_the_existing_frontend_design(self):
        page = self.page_text()

        self.assertIn('name="viewport" content="width=device-width,initial-scale=1"', page)
        self.assertIn('href="/static/style.css', page)
        self.assertIn("auth-screen", page)
        self.assertIn("auth-card", page)
        self.assertIn("@media (max-width: 600px)", page)

    def test_page_documents_instagram_oauth_and_account_data(self):
        page = self.page_text()

        self.assertIn("Login for Business", page)
        self.assertIn("graph.facebook.com", page)
        self.assertIn("instagram_basic", page)
        self.assertIn("instagram_manage_contents", page)
        self.assertIn("encrypted", page)
        self.assertIn("TOKEN_ENCRYPTION_KEY", page)
        self.assertIn("insights", page)

    def test_page_documents_ai_generation_and_providers(self):
        page = self.page_text()

        self.assertIn("Cloudflare Workers AI", page)
        self.assertIn("FLUX Schnell", page)
        self.assertIn("OpenAI-compatible", page)
        self.assertIn("Google Trends", page)
        self.assertIn("FFmpeg", page)

    def test_page_explains_human_approval_before_publishing(self):
        page = self.page_text()

        self.assertIn("approval before anything is published", page)
        self.assertIn("AUTO_PUBLISH", page)
        self.assertIn("explicitly approve", page)
        self.assertIn("ineligible", page)

    def test_page_gives_accurate_deletion_instructions_and_real_contact(self):
        page = self.page_text()

        self.assertIn("Log out", page)
        self.assertIn("deletes the post from Instagram", page)
        self.assertIn("removes the stored Reel media", page)
        self.assertIn("https://github.com/vennelasuguru/TrendPilot-AI-2", page)
        # No support inbox exists for this project, so none may be invented.
        self.assertNotIn("mailto:", page)
        self.assertNotIn("support@", page)

    def test_login_screen_links_the_privacy_policy(self):
        root = Path(__file__).resolve().parents[1]
        index = (root / "frontend" / "static" / "index.html").read_text(encoding="utf-8")

        self.assertIn('href="/privacy-policy"', index)

    def test_vercel_proxy_keeps_serving_the_public_page(self):
        root = Path(__file__).resolve().parents[1]
        import json

        for config_path in (root / "vercel.json", root / "frontend" / "vercel.json"):
            with self.subTest(config=str(config_path)):
                config = json.loads(config_path.read_text(encoding="utf-8"))
                rewrite = config["rewrites"][0]
                self.assertEqual(rewrite["source"], "/(.*)")
                self.assertTrue(rewrite["destination"].endswith("/$1"))


if __name__ == "__main__":
    unittest.main()
