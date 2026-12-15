import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import app
from PIL import Image


class ScheduledPublishingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_patch = patch.object(
            app, "DB", Path(self.directory.name) / "scheduled-publishing.db"
        )
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.outputs = Path(self.directory.name) / "outputs"
        self.outputs.mkdir()
        self.outputs_patch = patch.object(app, "OUTPUTS", self.outputs)
        self.outputs_patch.start()
        self.addCleanup(self.outputs_patch.stop)
        self.current = datetime(2026, 12, 9, 15, 0, tzinfo=app.TZ)
        self.now_patch = patch.object(app, "now", return_value=self.current)
        self.now_patch.start()
        self.addCleanup(self.now_patch.stop)
        app.init_db()

    def _insert_post(
        self,
        post_id,
        status="scheduled",
        scheduled_at=None,
        publishing_started_at=None,
    ):
        Image.new("RGB", (4, 4), "red").save(
            self.outputs / f"post-{post_id}.png"
        )
        with app.connect() as connection:
            connection.execute(
                """
                INSERT INTO posts(
                    id,topic,caption,hashtags,image_path,scheduled_at,status,
                    created_at,owner_user_id,publishing_started_at,approved_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    post_id,
                    f"Post {post_id}",
                    f"Caption {post_id}",
                    "[]",
                    f"post-{post_id}.png",
                    (scheduled_at or self.current - timedelta(hours=1)).isoformat(),
                    status,
                    self.current.isoformat(),
                    "test-user",
                    publishing_started_at.isoformat() if publishing_started_at else None,
                    self.current.isoformat() if status in ("approved", "scheduled", "published", "publishing") else None,
                ),
            )

    def _publisher_mocks(self, publish_post):
        return (
            patch.object(app, "AUTO_PUBLISH", True),
            patch.object(
                app,
                "account_for_owner",
                return_value={"access_token": "token", "ig_user_id": "account"},
            ),
            patch.object(app, "signed_media_url", return_value="https://example.test/image.png"),
            patch.object(app, "publish_post", side_effect=publish_post),
            patch.object(app, "log"),
        )

    def test_startup_schedules_an_immediate_publishing_recovery_run(self):
        scheduler = Mock(running=False)
        startup_time = datetime(2026, 12, 9, 5, 0, tzinfo=app.TZ)
        with patch.object(app, "init_db"), patch.object(app, "scheduler", scheduler):
            with patch.object(app, "SCHEDULER_ENABLED", True):
                with patch.object(app, "now", return_value=startup_time):
                    app.startup()

        publisher_job = next(
            call for call in scheduler.add_job.call_args_list
            if call.kwargs.get("id") == "publisher"
        )
        self.assertEqual(publisher_job.kwargs["next_run_time"], startup_time)

    def test_restart_does_not_retry_failed_posts(self):
        self._insert_post(1)
        self._insert_post(2)
        self._insert_post(3, status="failed")
        self._insert_post(4, status="published")
        published_ids = []

        def publish(post, **_kwargs):
            published_ids.append(post["id"])
            return {"instagram_id": f"instagram-{post['id']}"}

        patches = self._publisher_mocks(publish)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            app.init_db()
            app.publish_due()
            app.publish_due()

        self.assertEqual(published_ids, [1, 2])
        with app.connect() as connection:
            rows = connection.execute(
                "SELECT id,status,scheduled_at FROM posts ORDER BY id"
            ).fetchall()
        self.assertEqual([row["status"] for row in rows], [
            "published", "published", "failed", "published"
        ])
        self.assertEqual(
            rows[0]["scheduled_at"],
            (self.current - timedelta(hours=1)).isoformat(),
        )
        calendar = app.calendar_posts(
            self.current.date().isoformat(),
            self.current.date().isoformat(),
            {"user_id": "test-user"},
        )
        self.assertEqual(calendar["posts"], [])
        self.assertEqual(
            sum(row["status"] == "published" for row in rows),
            3,
        )

    def test_scheduled_post_waits_until_its_configured_time(self):
        scheduled_at = self.current + timedelta(minutes=2)
        self._insert_post(1, scheduled_at=scheduled_at)
        attempts = []
        patches = self._publisher_mocks(
            lambda post, **_kwargs: (
                attempts.append(post["id"]) or {"instagram_id": "instagram-1"}
            )
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            app.publish_due()
            self.assertEqual(attempts, [])
            with patch.object(app, "now", return_value=scheduled_at):
                app.publish_due()

        self.assertEqual(attempts, [1])
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,published_at FROM posts WHERE id=1"
            ).fetchone()
        self.assertEqual(post["status"], "published")
        self.assertTrue(post["published_at"])

    def test_publish_error_is_failed_without_automatic_retry(self):
        self._insert_post(1)
        attempts = []

        def publish(post, **_kwargs):
            attempts.append(post["id"])
            if len(attempts) == 1:
                raise RuntimeError("Instagram connection error")
            return {"instagram_id": "instagram-1"}

        patches = self._publisher_mocks(publish)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            app.publish_due()
            app.publish_due()
        self.assertEqual(attempts, [1])
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,error,publish_attempts,publish_next_attempt_at FROM posts WHERE id=1"
            ).fetchone()
        self.assertEqual(post["status"], "failed")
        self.assertEqual(post["error"], "Instagram connection error")
        self.assertEqual(post["publish_attempts"], 1)
        self.assertIsNone(post["publish_next_attempt_at"])

    def test_stale_in_progress_post_is_failed_instead_of_retried(self):
        self._insert_post(
            1,
            status="publishing",
            publishing_started_at=self.current - timedelta(minutes=10),
        )
        published_ids = []

        def publish(post, **_kwargs):
            published_ids.append(post["id"])
            return {"instagram_id": "instagram-1"}

        patches = self._publisher_mocks(publish)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            app.init_db()
            app.publish_due()

        self.assertEqual(published_ids, [])
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,error FROM posts WHERE id=1"
            ).fetchone()
        self.assertEqual(post["status"], "failed")
        self.assertIn("Automatic retry stopped", post["error"])

    def test_legacy_queued_retries_are_failed_and_not_published(self):
        self._insert_post(1)
        with app.connect() as connection:
            connection.execute(
                "UPDATE posts SET publish_next_attempt_at=? WHERE id=1",
                ((self.current + timedelta(minutes=1)).isoformat(),),
            )
        published_ids = []
        patches = self._publisher_mocks(
            lambda post, **_kwargs: published_ids.append(post["id"])
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            app.publish_due()

        self.assertEqual(published_ids, [])
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,publish_next_attempt_at FROM posts WHERE id=1"
            ).fetchone()
        self.assertEqual(post["status"], "scheduled")
        self.assertIsNotNone(post["publish_next_attempt_at"])


if __name__ == "__main__":
    unittest.main()
