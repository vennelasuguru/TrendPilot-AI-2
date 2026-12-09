import tempfile
import unittest
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import app
import imagegen
from fastapi import HTTPException
from post_utils import (
    caption_with_hashtags,
    deduplicate_caption_hashtags,
    normalize_hashtags,
)
from publisher import publish_post

TEST_USER = {"user_id": "test-user"}


class PostHashtagTests(unittest.TestCase):
    def test_normalizes_and_deduplicates_tags_case_insensitively(self):
        self.assertEqual(
            normalize_hashtags(["#Launch", "launch", "Trend Pilot", "", "#AI"]),
            ["Launch", "AI"],
        )

    def test_deduplicates_caption_tags_and_appends_only_missing_tags(self):
        caption = deduplicate_caption_hashtags(
            "A useful update #Launch #launch, with #AI."
        )
        self.assertEqual(caption, "A useful update #Launch, with #AI.")
        self.assertEqual(
            caption_with_hashtags(caption, ["launch", "AI", "New"]),
            "A useful update #Launch, with #AI.\n\n#New",
        )

    def test_hashtags_are_matched_as_whole_tags_not_substrings(self):
        self.assertEqual(
            caption_with_hashtags("Explore #trending", ["trend"]),
            "Explore #trending\n\n#trend",
        )

    def test_serialized_posts_deduplicate_tags_for_all_statuses(self):
        for status in (
            "pending_approval",
            "approved",
            "scheduled",
            "published",
            "failed",
            "rejected",
        ):
            post = app.post_json({
                "id": 1,
                "caption": "Post #Launch #launch",
                "hashtags": '["launch", "AI", "ai"]',
                "image_path": "/media/post.png",
                "status": status,
            })
            self.assertEqual(post["caption"], "Post #Launch")
            self.assertEqual(post["hashtags"], ["AI"])
            self.assertEqual(post["image_url"], "/media/post.png")

    def test_calendar_serialization_preserves_caption_and_all_hashtags(self):
        post = app.post_json({
            "id": 1,
            "caption": "Post #Launch #launch",
            "hashtags": '["launch", "AI", "ai"]',
            "image_path": "/media/post.png",
        }, preserve_content=True)

        self.assertEqual(post["caption"], "Post #Launch #launch")
        self.assertEqual(post["hashtags"], ["launch", "AI", "ai"])


class ImagePersistenceTests(unittest.TestCase):
    def test_downloaded_images_are_written_to_the_configured_output_directory(self):
        response = MagicMock()
        response.headers = {"Content-Type": "image/png"}
        response.iter_content.return_value = [b"\x89PNG\r\n\x1a\nimage"]
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(imagegen, "OUTPUTS", Path(directory)):
                with patch.object(imagegen.requests, "get", return_value=response):
                    image_path = Path(
                        imagegen.persist_image("https://images.example/image")
                    )

            self.assertTrue(image_path.is_file())
            self.assertEqual(image_path.suffix, ".png")
            self.assertEqual(image_path.read_bytes(), b"\x89PNG\r\n\x1a\nimage")

    def test_generated_draft_uses_persistent_media_reference_and_clean_tags(self):
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.__exit__.return_value = False
        connection.execute.return_value.fetchone.return_value = None

        with tempfile.TemporaryDirectory() as directory:
            generated_file = Path(directory) / "generated.png"
            generated_file.write_bytes(b"\x89PNG\r\n\x1a\nimage")
            with patch.object(app, "connect", return_value=connection):
                with patch.object(app, "generate_post", return_value={
                    "caption": "Read more #Trend #trend",
                    "hashtags": ["Trend", "AI", "ai"],
                    "image_prompt": "A suitable visual",
                }):
                    with patch.object(
                        app,
                        "create_post_image",
                        return_value="https://images.example/image",
                    ):
                        with patch.object(
                            app, "persist_image", return_value=str(generated_file)
                        ):
                            draft = app.generate_draft_assets("Trend", "source")
            self.assertEqual(draft["caption"], "Read more #Trend")
            self.assertEqual(draft["hashtags"], ["AI"])
            self.assertEqual(draft["image_path"], "/media/generated.png")


class PublisherTests(unittest.TestCase):
    def test_publish_caption_preserves_caption_and_all_hashtags(self):
        media_response = MagicMock(ok=True)
        media_response.json.return_value = {"id": "creation-id"}
        published_response = MagicMock(ok=True)
        published_response.json.return_value = {"id": "instagram-id"}
        environment = {
            "META_ACCESS_TOKEN": "test-token",
            "IG_USER_ID": "test-account",
            "PUBLIC_BASE_URL": "https://trendpilot.example",
        }
        caption = "A" * 250 + " #Launch #launch"
        with patch.dict("os.environ", environment, clear=False):
            with patch("publisher.requests.post", side_effect=[
                media_response, published_response
            ]) as post_request:
                result = publish_post({
                    "caption": caption,
                    "hashtags": ["launch", "AI", "ai"],
                    "image_path": "/media/post.png",
                }, access_token="test-token", ig_user_id="test-account")

        self.assertEqual(result, {"instagram_id": "instagram-id"})
        media_payload = post_request.call_args_list[0].kwargs["data"]
        self.assertEqual(
            media_payload["caption"],
            f"{caption}\n\n#launch #AI #ai",
        )
        self.assertEqual(
            media_payload["image_url"],
            "https://trendpilot.example/media/post.png",
        )


class PostNowWorkflowTests(unittest.TestCase):
    def test_post_now_rejects_posts_without_human_approval(self):
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.__exit__.return_value = False
        connection.execute.return_value.fetchone.return_value = {
            "id": 9,
            "status": "pending_approval",
        }

        with patch.object(app, "connect", return_value=connection):
            with patch.object(app, "account_for_owner", return_value={
                "access_token": "test-token", "ig_user_id": "test-account"
            }):
                with patch.object(app, "signed_media_url", return_value="https://trendpilot.example/signed"):
                    with patch.object(app, "publish_post") as publish:
                        with self.assertRaises(HTTPException) as error:
                            app.publish_now_immediately(9, TEST_USER)

        self.assertEqual(error.exception.status_code, 409)
        publish.assert_not_called()

    def test_post_now_uses_the_instagram_publisher_for_an_approved_post(self):
        row = {
            "id": 9,
            "status": "approved",
            "caption": "Post #Launch",
            "hashtags": '["AI"]',
            "image_path": "/media/post.png",
            "owner_user_id": "test-user",
        }
        claim_connection = MagicMock()
        claim_connection.__enter__.return_value = claim_connection
        claim_connection.__exit__.return_value = False
        claim_connection.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=row)),
            MagicMock(rowcount=1),
        ]
        finish_connection = MagicMock()
        finish_connection.__enter__.return_value = finish_connection
        finish_connection.__exit__.return_value = False
        finish_connection.execute.return_value = MagicMock(rowcount=1)

        with patch.object(
            app, "connect", side_effect=[claim_connection, finish_connection]
        ):
            with patch.object(app, "account_for_owner", return_value={
                "access_token": "test-token", "ig_user_id": "test-account"
            }):
                with patch.object(app, "signed_media_url", return_value="https://trendpilot.example/signed"):
                    with patch.object(app, "publish_post", return_value={
                        "instagram_id": "published-id"
                    }) as publish:
                        with patch.object(app, "log"):
                            result = app.publish_now_immediately(9, TEST_USER)

        publish.assert_called_once_with(
            row,
            access_token="test-token",
            ig_user_id="test-account",
            image_url="https://trendpilot.example/signed",
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["instagram_id"], "published-id")


class CalendarPersistenceTests(unittest.TestCase):
    def test_approval_schedules_post_and_repeated_approval_keeps_the_same_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app, "DB", Path(directory) / "approval.db"):
                app.init_db()
                with app.connect() as connection:
                    connection.execute(
                        """
                        INSERT INTO posts(
                            topic,caption,hashtags,image_path,status,created_at,owner_user_id
                        ) VALUES(?,?,?,?,?,?,?)
                        """,
                        (
                            "Approval test",
                            "Caption",
                            "[]",
                            "/media/approval.png",
                            "pending_approval",
                            app.now().isoformat(),
                            "test-user",
                        ),
                    )

                result = app.approve_post(1, TEST_USER)
                repeated_result = app.approve_post(1, TEST_USER)
                post_date = app.datetime.fromisoformat(
                    result["scheduled_at"]
                ).date().isoformat()
                calendar = app.calendar_posts(post_date, post_date, TEST_USER)

                with app.connect() as connection:
                    post = connection.execute(
                        "SELECT status,scheduled_at,recommended_at FROM posts WHERE id=1"
                    ).fetchone()

            self.assertEqual(result["status"], "scheduled")
            self.assertEqual(repeated_result["scheduled_at"], result["scheduled_at"])
            self.assertEqual(post["status"], "scheduled")
            self.assertEqual(post["scheduled_at"], post["recommended_at"])
            self.assertEqual(len(calendar["posts"]), 1)
            self.assertEqual(calendar["posts"][0]["image_url"], "/media/approval.png")

    def test_approval_leaves_post_pending_when_no_schedule_slot_is_available(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app, "DB", Path(directory) / "approval-error.db"):
                app.init_db()
                with app.connect() as connection:
                    connection.execute(
                        """
                        INSERT INTO posts(status,created_at,owner_user_id)
                        VALUES(?,?,?)
                        """,
                        ("pending_approval", app.now().isoformat(), "test-user"),
                    )

                with patch.object(app, "next_schedule_slots", return_value=[]):
                    with self.assertRaises(HTTPException) as error:
                        app.approve_post(1, TEST_USER)

                with app.connect() as connection:
                    post = connection.execute(
                        "SELECT status,error FROM posts WHERE id=1"
                    ).fetchone()

            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(post["status"], "pending_approval")
            self.assertIn("No available schedule slots", post["error"])

    def test_rescheduling_a_post_updates_the_calendar_record(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app, "DB", Path(directory) / "calendar.db"):
                app.init_db()
                scheduled = app.now() + timedelta(days=2)
                post_date = scheduled.date().isoformat()
                with app.connect() as connection:
                    connection.execute(
                        """
                        INSERT INTO posts(
                            topic,caption,hashtags,image_path,status,created_at,owner_user_id
                        ) VALUES(?,?,?,?,?,?,?)
                        """,
                        (
                            "Calendar test",
                            "Caption #Launch #launch",
                            json.dumps(["launch", "AI"]),
                            "/media/calendar.png",
                            "approved",
                            app.now().isoformat(),
                            "test-user",
                        ),
                    )
                connection.close()

                result = app.reschedule(
                    1,
                    {"scheduled_at": scheduled.isoformat()},
                    TEST_USER,
                )
                calendar = app.calendar_posts(post_date, post_date, TEST_USER)

            self.assertEqual(result["status"], "scheduled")
            self.assertEqual(len(calendar["posts"]), 1)
            self.assertEqual(calendar["posts"][0]["status"], "scheduled")
            self.assertEqual(calendar["posts"][0]["image_url"], "/media/calendar.png")
            self.assertEqual(calendar["posts"][0]["caption"], "Caption #Launch #launch")
            self.assertEqual(calendar["posts"][0]["hashtags"], ["launch", "AI"])


if __name__ == "__main__":
    unittest.main()
