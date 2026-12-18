import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import authentication


class ScheduledTechnologyAutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.db_patch = patch.object(app, "DB", root / "automation.db")
        self.outputs_patch = patch.object(app, "OUTPUTS", root / "outputs")
        self.db_patch.start()
        self.outputs_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.outputs_patch.stop)
        app.init_db()
        self.owner = "technology-automation-owner"
        created = app.now().isoformat()
        with app.connect() as connection:
            connection.execute("INSERT INTO users(id,created_at) VALUES(?,?)", (self.owner, created))
            connection.execute(
                """INSERT INTO instagram_accounts(user_id,ig_user_id,username,access_token_ciphertext,
                   created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                (self.owner, "ig-technology-test", "tech_test", "not-a-real-token", created, created),
            )
            # Automation follows the account the user has authorized, so the
            # recovery and autopilot jobs need a live session for this owner.
            authentication.create_session(connection, self.owner)

    def tearDown(self):
        self.temp.cleanup()

    def test_no_evergreen_or_unrelated_topic_is_generated_when_feeds_have_no_eligible_stories(self):
        created = app.now().isoformat()
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO trends(topic,source,url,score,discovered_at) VALUES(?,?,?,?,?)",
                ("Actor announces a new film premiere", "Entertainment RSS",
                 "https://news.example.test/film", 1, created),
            )
        with patch.object(app, "acquire_process_lock", return_value=True), \
                patch.object(app, "release_process_lock"), \
                patch.object(app, "discover_and_store", return_value=[]), \
                patch.object(app, "generate_draft_assets") as generate:
            app._autopilot_for_user(self.owner)
        generate.assert_not_called()
        with app.connect() as connection:
            posts = connection.execute("SELECT topic FROM posts WHERE owner_user_id=?", (self.owner,)).fetchall()
            run = connection.execute(
                "SELECT status,generated_count,error FROM daily_generation_runs WHERE run_date=?",
                (f"{app.now().date().isoformat()}:{self.owner}",),
            ).fetchone()
        self.assertEqual(posts, [])
        self.assertEqual(run["status"], "incomplete")
        self.assertEqual(run["generated_count"], 0)
        self.assertIn("technology drafts", run["error"])

    def test_automatic_topic_generation_saves_one_pending_draft_with_article_context(self):
        created = app.now().isoformat()
        topic = "Machine learning system improves malware detection"
        with app.connect() as connection:
            trend_insert = connection.execute(
                """INSERT INTO trends(topic,source,summary,url,score,discovered_at,category)
                   VALUES(?,?,?,?,?,?,?) RETURNING id""",
                (topic, "Google News Cybersecurity", "Researchers describe improved malware detection.",
                 "https://news.example.test/ml-security", 400, created, "Machine learning"),
            )
            trend_id = trend_insert.fetchone()["id"]
        draft = {"caption": "Machine learning adds a new defensive signal.",
                 "hashtags": ["MachineLearning", "Cybersecurity"],
                 "image_path": "/media/ml-security.jpg"}
        with patch.object(app, "DAILY_TARGET", 1), \
                patch.object(app, "MAX_GENERATION_ATTEMPTS", 1), \
                patch.object(app, "acquire_process_lock", return_value=True), \
                patch.object(app, "release_process_lock"), \
                patch.object(app, "discover_and_store", return_value=[]), \
                patch.object(app, "generate_draft_assets", return_value=draft) as generate:
            app._autopilot_for_user(self.owner)
            repeated = app.generate_post_from_trend(trend_id, {"user_id": self.owner})

        self.assertIn("Researchers describe improved malware detection", generate.call_args.args[1])
        self.assertTrue(repeated["existing"])
        generate.assert_called_once()
        with app.connect() as connection:
            posts = connection.execute(
                "SELECT id,status,source_url,trend_id FROM posts WHERE owner_user_id=? AND topic=?",
                (self.owner, topic),
            ).fetchall()
            generation = connection.execute(
                "SELECT status,post_id FROM trend_post_generation WHERE owner_user_id=?",
                (self.owner,),
            ).fetchone()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["status"], "pending_approval")
        self.assertEqual(posts[0]["source_url"], "https://news.example.test/ml-security")
        self.assertEqual(generation["status"], "completed")
        self.assertEqual(generation["post_id"], posts[0]["id"])

    def test_incomplete_generation_is_retried_by_recovery_job(self):
        today_key = f"{app.now().date().isoformat()}:{self.owner}"
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO daily_generation_runs(run_date,status,run_token,started_at,updated_at,generated_count,error) "
                "VALUES(?,'incomplete','previous-run',?,?,0,'temporary image provider error')",
                (today_key, app.now().isoformat(), app.now().isoformat()),
            )
        with patch.object(app, "_autopilot_for_user") as retry:
            app.recover_technology_generation()
        retry.assert_called_once_with(self.owner)

    def test_permanent_quota_failure_is_not_retried_until_the_next_day(self):
        today_key = f"{app.now().date().isoformat()}:{self.owner}"
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO daily_generation_runs(run_date,status,run_token,started_at,updated_at,generated_count,error) "
                "VALUES(?,'failed','previous-run',?,?,0,?)",
                (today_key, app.now().isoformat(), app.now().isoformat(), "permanent: daily quota exhausted"),
            )
        with patch.object(app, "_autopilot_for_user") as retry:
            app.recover_technology_generation()
        retry.assert_not_called()

    def test_automation_is_skipped_when_no_account_is_authenticated(self):
        with app.connect() as connection:
            connection.execute("DELETE FROM auth_sessions")
        with patch.object(app, "_autopilot_for_user") as retry, \
                patch.object(app, "_generate_suggestions_for_user") as suggestions, \
                patch.object(app, "generate_daily_reel_suggestions") as reels:
            app.recover_technology_generation()
            app.autopilot()
        retry.assert_not_called()
        suggestions.assert_not_called()
        reels.assert_not_called()

    def test_trend_refresh_failure_is_saved_for_dashboard_without_erasing_topics(self):
        created = app.now().isoformat()
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO trends(topic,source,url,score,discovered_at,category) VALUES(?,?,?,?,?,?)",
                ("Python compiler adds type improvements", "Programming RSS",
                 "https://news.example.test/python", 500, created, "Programming languages"),
            )
        with patch.object(app, "discover_trends", side_effect=RuntimeError("all RSS feeds unavailable")):
            with self.assertRaisesRegex(RuntimeError, "all RSS feeds unavailable"):
                app.discover_and_store()
        dashboard = app.dashboard({"user_id": self.owner})
        self.assertEqual(dashboard["trend_discovery"]["status"], "failed")
        self.assertIn("all RSS feeds unavailable", dashboard["trend_discovery"]["error"])
        self.assertTrue(any(row["topic"] == "Python compiler adds type improvements" for row in dashboard["trends"]))

    def test_trend_upsert_updates_existing_story_without_ambiguous_columns(self):
        story = {
            "topic": "Python release adds safer dependency verification",
            "source": "Python Security Blog",
            "summary": "A new package verification feature is available.",
            "url": "https://news.example.test/python-verification",
            "score": 25,
            "popularity": 25,
            "category": "Programming languages",
            "hashtags": ["Python", "Security"],
        }
        with patch.object(app, "discover_trends", return_value=[story]):
            app.discover_and_store()
            updated = {**story, "summary": "The feature now verifies package provenance.",
                       "score": 50, "popularity": 50}
            with patch.object(app, "discover_trends", return_value=[updated]):
                app.discover_and_store()

        with app.connect() as connection:
            rows = connection.execute(
                "SELECT summary,score,category,hashtags FROM trends WHERE topic=?",
                (story["topic"],),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["summary"], updated["summary"])
        self.assertEqual(rows[0]["score"], 50)
        self.assertEqual(rows[0]["category"], "Programming languages")
        self.assertEqual(json.loads(rows[0]["hashtags"]), ["Python", "Security"])


if __name__ == "__main__":
    unittest.main()
