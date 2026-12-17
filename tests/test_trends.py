import unittest
from types import SimpleNamespace
from unittest.mock import patch

import trends


class SoftwareTrendFilterTests(unittest.TestCase):
    def test_accepts_software_and_it_topics_and_rejects_unrelated_headlines(self):
        accepted = (
            ("Python 3.14 introduces a new feature", "Programming languages"),
            ("Java 25 is now available", "Programming languages"),
            ("TypeScript adds a new compiler feature", "Programming languages"),
            ("C++ compiler adds a new language feature", "Programming languages"),
            ("Go 1.25 improves concurrency", "Programming languages"),
            ("React Native adds a new mobile development feature", "Mobile development"),
            ("React 19 introduces a new feature", "Web development"),
            ("Angular releases a new framework version", "Web development"),
            ("Cursor editor adds a coding workflow", "AI in software development"),
            ("Claude Code adds a software development feature", "AI in software development"),
            ("GitHub Copilot adds an AI coding assistant", "AI in software development"),
            ("ChatGPT adds a software coding feature", "AI in software development"),
            ("Google Cloud adds a new service", "Cloud computing"),
            ("Terraform improves infrastructure deployment", "DevOps"),
            ("PostgreSQL announces a new release", "Databases"),
            ("Playwright expands automation testing", "Software testing"),
            ("OWASP updates application security guidance", "Cybersecurity"),
            ("Flutter adds a mobile development feature", "Mobile development"),
            ("GraphQL announces a new API feature", "Software architecture"),
            ("Developer tools receive engineering innovations", "IT industry updates"),
            ("Kubernetes improves cloud deployment", "DevOps"),
        )
        for headline, category in accepted:
            with self.subTest(headline=headline):
                self.assertEqual(trends.topic_category(headline), category)

        rejected = (
            "Election campaign enters its final week",
            "National team wins the cricket final",
            "Actor announces a new film",
            "New smartphone color unveiled",
            "Scientists discover a distant planet",
            "ChatGPT becomes popular among students",
            "React to the latest celebrity interview",
            "Political candidates debate AI regulation at election rally",
            "ChatGPT actor appears in a new film premiere",
            "Robotics team wins the cricket championship",
            "Gemini horoscope predicts a travel opportunity",
            "AI lifestyle influencers launch a beauty routine",
        )
        for headline in rejected:
            with self.subTest(headline=headline):
                self.assertIsNone(trends.topic_category(headline))

    def test_allowlist_covers_requested_technology_areas(self):
        headlines = (
            "Artificial intelligence model improves document reasoning",
            "Machine learning system detects new malware variants",
            "ChatGPT adds a new coding workspace",
            "Google Gemini model adds offline reasoning features",
            "Anthropic Claude model improves code generation",
            "Cybersecurity researchers disclose a software vulnerability",
            "Rust programming language ships a compiler update",
            "Enterprise software platform adds workflow automation",
            "Cloud computing providers expand GPU infrastructure",
            "DevOps team adopts Kubernetes deployment tooling",
            "Humanoid robotics startup demonstrates a new robot platform",
            "Semiconductor manufacturer opens advanced chip fabrication line",
            "Technology startup raises funding for software development platform",
        )
        for headline in headlines:
            with self.subTest(headline=headline):
                self.assertIsNotNone(trends.topic_category(headline))

    def test_discovery_filters_broad_google_trends_results(self):
        parsed = SimpleNamespace(
            bozo=False,
            entries=[
                {"title": "Rust language adds async improvements", "link": "https://example.test/rust", "ht_approx_traffic": "2K+"},
                {"title": "Python adds a new language feature", "link": "javascript:alert(1)"},
                {"title": "Local team wins championship", "link": "https://example.test/sports"},
                {"title": "Spring Boot improves application development", "link": "https://example.test/spring"},
            ],
        )
        with patch.object(trends, "make_session", return_value=object()):
            with patch.object(trends, "fetch_feed", return_value=parsed):
                discovered = trends.discover_trends()

        self.assertEqual(
            [item["topic"] for item in discovered],
            ["Rust language adds async improvements", "Spring Boot improves application development"],
        )
        self.assertTrue(all(trends.is_software_it_topic(item["topic"]) for item in discovered))
        self.assertEqual(discovered[1]["category"], "Web development")
        self.assertEqual(discovered[0]["popularity"], 2000)
        self.assertEqual(discovered[0]["popularity_source"], "Google Trends reported approximate traffic")
        self.assertEqual(discovered[0]["url"], "https://example.test/rust")
        self.assertEqual(discovered[0]["display_title"], discovered[0]["topic"])

    def test_discovery_reports_total_feed_failure_instead_of_silent_empty_success(self):
        with patch.object(trends, "make_session", return_value=object()):
            with patch.object(trends, "fetch_feed", side_effect=RuntimeError("offline")):
                with self.assertRaisesRegex(RuntimeError, "All 13 trend feeds failed"):
                    trends.discover_trends()

    def test_filter_removes_unrelated_legacy_rows_without_mutating_them(self):
        rows = [
            {"topic": "Docker improves deployment", "id": 1},
            {"topic": "Cricket final results", "id": 2},
        ]

        filtered = trends.filter_software_it_topics(rows)

        self.assertEqual(
            filtered,
            [{"topic": "Docker improves deployment", "id": 1, "category": "DevOps"}],
        )
        self.assertEqual(len(rows), 2)

    def test_display_title_is_short_but_original_headline_is_preserved(self):
        headline = (
            "GitHub Copilot introduces a major new coding workflow for developers "
            "building enterprise software applications across cloud environments"
        )

        shortened = trends.display_title(headline)

        self.assertLessEqual(len(shortened), 76)
        self.assertTrue(shortened.endswith("…"))
        self.assertIn("enterprise software applications", headline)

    def test_only_source_reported_trend_traffic_is_returned_as_popularity(self):
        self.assertEqual(trends._popularity_value({"ht_approx_traffic": "2K+"}), 2000)
        self.assertEqual(trends._popularity_value({"ht_approx_traffic": "1.5M+"}), 1500000)
        self.assertIsNone(trends._popularity_value({}))
        self.assertIsNone(trends._popularity_value({"ht_approx_traffic": "not reported"}))

    def test_article_links_must_be_absolute_http_urls_without_embedded_credentials(self):
        self.assertTrue(trends.valid_article_url("https://news.example.test/story"))
        self.assertTrue(trends.valid_article_url("http://news.example.test/story"))
        for url in ("", "javascript:alert(1)", "//news.example.test/story",
                    "https://user:password@news.example.test/story", "not a url",
                    "https://news.example.test:bad/story", "http://localhost/story",
                    "http://127.0.0.1/story", "http://news/story"):
            with self.subTest(url=url):
                self.assertFalse(trends.valid_article_url(url))

    def test_diversity_round_robins_categories_and_drops_similar_topics(self):
        items = [
            {"topic": "Cursor adds a new AI coding agent", "category": "AI in software development"},
            {"topic": "Cursor adds an AI coding agent", "category": "AI in software development"},
            {"topic": "Python improves developer tooling", "category": "Programming languages"},
            {"topic": "AWS expands cloud computing services", "category": "Cloud computing"},
            {"topic": "Kubernetes improves application deployment", "category": "DevOps"},
        ]

        diversified = trends.diversify_topics(items)

        self.assertEqual(
            [item["category"] for item in diversified],
            [
                "AI in software development",
                "Programming languages",
                "Cloud computing",
                "DevOps",
            ],
        )
        self.assertEqual(len(diversified), 4)


if __name__ == "__main__":
    unittest.main()
