import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from fastapi import HTTPException


class TrendPostGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.db_patch = patch.object(app, "DB", root / "trend-posts.db")
        self.output_patch = patch.object(app, "OUTPUTS", root / "outputs")
        self.db_patch.start()
        self.output_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.output_patch.stop)
        app.init_db()
        self.owner = "trend-post-owner"
        self.user = {"user_id": self.owner}
        self.created_at = app.now().isoformat()
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO users(id,created_at) VALUES(?,?)",
                (self.owner, self.created_at),
            )
            connection.execute(
                """INSERT INTO trends(topic,source,summary,url,score,discovered_at,category)
                   VALUES(?,?,?,?,?,?,?)""",
                ("Python 3.15 improves concurrency", "Google News Programming",
                 "The release improves concurrency for Python services.",
                 "https://news.example.test/python-315", 900, self.created_at,
                 "Programming languages"),
            )
            self.trend_id = connection.execute("SELECT id FROM trends").fetchone()["id"]

    def tearDown(self):
        self.temp.cleanup()

    def test_selected_trend_creates_source_linked_pending_draft_once(self):
        assets = {"caption": "Python services gain clearer concurrency controls.",
                  "hashtags": ["Python", "Software"], "image_path": "/media/python.jpg"}
        with patch.object(app, "generate_draft_assets", return_value=assets) as generate:
            result = app.generate_post_from_trend(self.trend_id, self.user)
            repeated = app.generate_post_from_trend(self.trend_id, self.user)

        self.assertEqual(result["status"], "pending_approval")
        self.assertEqual(repeated["post_id"], result["post_id"])
        self.assertTrue(repeated["existing"])
        generate.assert_called_once()
        self.assertIn("The release improves concurrency", generate.call_args.args[1])
        with app.connect() as connection:
            post = connection.execute(
                "SELECT * FROM posts WHERE id=? AND owner_user_id=?",
                (result["post_id"], self.owner),
            ).fetchone()
        self.assertEqual(post["status"], "pending_approval")
        self.assertIsNone(post["scheduled_at"])
        self.assertEqual(post["source_url"], "https://news.example.test/python-315")
        self.assertEqual(post["trend_id"], self.trend_id)
        visible = next(item for item in app.dashboard(self.user)["posts"] if item["id"] == result["post_id"])
        self.assertEqual(visible["status"], "pending_approval")

    def test_failed_image_generation_does_not_insert_a_post_and_can_retry(self):
        with patch.object(app, "generate_draft_assets", side_effect=RuntimeError("Cloudflare quota")):
            with self.assertRaises(HTTPException) as error:
                app.generate_post_from_trend(self.trend_id, self.user)
        self.assertEqual(error.exception.status_code, 502)
        with app.connect() as connection:
            count = connection.execute("SELECT COUNT(*) AS n FROM posts").fetchone()["n"]
            job = connection.execute(
                "SELECT status,error FROM trend_post_generation WHERE owner_user_id=? AND trend_id=?",
                (self.owner, self.trend_id),
            ).fetchone()
        self.assertEqual(count, 0)
        self.assertEqual(job["status"], "failed")
        self.assertIn("Cloudflare quota", job["error"])

    def test_stale_generation_claim_is_recovered(self):
        stale = (app.now() - app.timedelta(minutes=31)).isoformat()
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO trend_post_generation(owner_user_id,trend_id,status,updated_at) VALUES(?,?,'processing',?)",
                (self.owner, self.trend_id, stale),
            )
        assets = {"caption": "Python services gain clearer concurrency controls.",
                  "hashtags": ["Python"], "image_path": "/media/python.jpg"}
        with patch.object(app, "generate_draft_assets", return_value=assets) as generate:
            result = app.generate_post_from_trend(self.trend_id, self.user)
        self.assertEqual(result["status"], "pending_approval")
        generate.assert_called_once()

    def test_ineligible_stored_trend_is_rejected_before_generation(self):
        with app.connect() as connection:
            connection.execute("UPDATE trends SET topic=? WHERE id=?", ("Cricket final results", self.trend_id))
        with patch.object(app, "generate_draft_assets") as generate:
            with self.assertRaises(HTTPException) as error:
                app.generate_post_from_trend(self.trend_id, self.user)
        self.assertEqual(error.exception.status_code, 422)
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
