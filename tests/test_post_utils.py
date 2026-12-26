import tempfile
import unittest
import json
import io
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import app
import imagegen
from PIL import Image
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

    def test_published_post_serialization_preserves_instagram_identity_and_url(self):
        post = app.post_json({
            "id": 44,
            "status": "published",
            "instagram_id": "existing-instagram-media-id",
            "instagram_permalink": "https://www.instagram.com/p/existing/",
            "caption": "Published caption",
            "hashtags": "[]",
            "image_path": "/media/published.jpg",
        })
        self.assertEqual(post["status"], "published")
        self.assertEqual(post["instagram_id"], "existing-instagram-media-id")
        self.assertEqual(post["instagram_permalink"], "https://www.instagram.com/p/existing/")

    def test_calendar_serialization_preserves_caption_and_all_hashtags(self):
        post = app.post_json({
            "id": 1,
            "caption": "Post #Launch #launch",
            "hashtags": '["launch", "AI", "ai"]',
            "image_path": "/media/post.png",
        }, preserve_content=True)

        self.assertEqual(post["caption"], "Post #Launch #launch")
        self.assertEqual(post["hashtags"], ["launch", "AI", "ai"])


class UnsplashPhotoTests(unittest.TestCase):
    def test_search_hotlinks_photo_tracks_download_and_returns_attribution(self):
        search_response = MagicMock()
        search_response.status_code = 200
        search_response.json.return_value = {
            "results": [{
                "id": "photo-123",
                "urls": {"regular": "https://images.unsplash.com/photo-123"},
                "links": {
                    "html": "https://unsplash.com/photos/photo-123",
                    "download_location": "https://api.unsplash.com/photos/photo-123/download",
                },
                "user": {
                    "name": "Photographer Name",
                    "links": {"html": "https://unsplash.com/@photographer"},
                },
            }],
        }
        tracked_response = MagicMock()
        tracked_response.status_code = 200
        with patch.dict(imagegen.os.environ, {"UNSPLASH_ACCESS_KEY": "test-key"}):
            with patch.object(
                imagegen.requests,
                "get",
                side_effect=[search_response, tracked_response],
            ) as get:
                photo = imagegen.search_unsplash_photo("Community gardening")

        self.assertEqual(photo["image_url"], "https://images.unsplash.com/photo-123")
        self.assertEqual(photo["photographer_name"], "Photographer Name")
        self.assertIn("utm_source=trendpilot_ai", photo["photographer_url"])
        self.assertIn("utm_medium=referral", photo["source_url"])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            get.call_args_list[1].args[0],
            "https://api.unsplash.com/photos/photo-123/download",
        )
        self.assertEqual(
            get.call_args_list[1].kwargs["headers"]["Authorization"],
            "Client-ID test-key",
        )
        self.assertEqual(
            get.call_args_list[0].kwargs["params"]["query"],
            "Community gardening",
        )

    def test_search_skips_previously_used_photo_ids(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "results": [
                {"id": "used", "urls": {"regular": "https://images.unsplash.com/used"}},
                {
                    "id": "fresh",
                    "urls": {"regular": "https://images.unsplash.com/fresh"},
                    "links": {
                        "html": "https://unsplash.com/photos/fresh",
                        "download_location": "https://api.unsplash.com/photos/fresh/download",
                    },
                    "user": {
                        "name": "Photographer",
                        "links": {"html": "https://unsplash.com/@photographer"},
                    },
                },
            ],
        }
        with patch.dict(imagegen.os.environ, {"UNSPLASH_ACCESS_KEY": "test-key"}):
            with patch.object(
                imagegen.requests,
                "get",
                side_effect=[response, MagicMock(status_code=200)],
            ) as get:
                photo = imagegen.search_unsplash_photo(
                    "Useful topic",
                    excluded_photo_ids={"used"},
                )

        self.assertEqual(photo["photo_id"], "fresh")
        self.assertEqual(get.call_count, 2)


class ProcessLockTests(unittest.TestCase):
    def test_existing_stale_lock_file_does_not_block_recovery_or_get_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_file = Path(directory) / "autopilot.lock"
            lock_file.write_text("dead-process-pid", encoding="ascii")
            with patch.object(app, "LOCK_FILE", lock_file):
                self.assertTrue(app.acquire_process_lock())
                self.assertFalse(app.acquire_process_lock())
                app.release_process_lock()
                self.assertTrue(lock_file.exists())
                self.assertTrue(app.acquire_process_lock())
                app.release_process_lock()
                self.assertTrue(lock_file.exists())


class ImagePersistenceTests(unittest.TestCase):
    def test_generated_draft_rejects_an_unprocessable_image(self):
        with tempfile.TemporaryDirectory() as directory:
            generated_file = Path(directory) / "broken.png"
            generated_file.write_bytes(b"not an image")
            with patch.object(app, "connect") as connection:
                connection.return_value.__enter__.return_value = connection.return_value
                connection.return_value.__exit__.return_value = False
                connection.return_value.execute.return_value.fetchone.return_value = None
                with patch.object(app, "_used_image_signatures", return_value=set()):
                    with patch.object(app, "generate_post", return_value={
                        "caption": "A useful caption.",
                        "hashtags": ["Useful"],
                        "image_prompt": "A clear editorial image.",
                    }):
                        with patch.object(
                            app, "create_post_image", return_value=str(generated_file)
                        ):
                            with self.assertRaisesRegex(RuntimeError, "invalid"):
                                app.generate_draft_assets("A useful topic", "source")

    def test_instagram_media_response_converts_and_crops_non_jpeg_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "generated.png"
            Image.new("RGBA", (1024, 1536), (20, 40, 60, 128)).save(path)

            converted = app.instagram_image_bytes(path)

        with Image.open(io.BytesIO(converted)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (1024, 1280))
            self.assertEqual(image.mode, "RGB")

    def test_downloaded_images_are_written_to_the_configured_output_directory(self):
        response = MagicMock()
        response.headers = {"Content-Type": "image/png"}
        response.iter_content.return_value = [b"\x89PNG\r\n\x1a\nimage"]
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(imagegen, "OUTPUTS", Path(directory)):
                with patch.object(imagegen.requests, "get", return_value=response):
                    with patch.object(app.media_storage, "store_file", return_value=False):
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
            Image.new("RGB", (4, 4), "red").save(generated_file)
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

    def test_publish_errors_include_meta_response_without_leaking_the_token(self):
        response = MagicMock(ok=False, status_code=400)
        response.text = "Invalid permission for access_token=test-token"
        with patch.dict("os.environ", {"PUBLIC_BASE_URL": "https://trendpilot.example"}):
            with patch("publisher.requests.post", return_value=response):
                with self.assertRaises(RuntimeError) as error:
                    publish_post(
                        {"caption": "A post", "hashtags": [], "image_path": "/media/post.png"},
                        access_token="test-token",
                        ig_user_id="test-account",
                        image_url="https://trendpilot.example/media/post.png",
                    )

        self.assertIn("Instagram media creation failed (400)", str(error.exception))
        self.assertIn("[redacted]", str(error.exception))
        self.assertNotIn("test-token", str(error.exception))

    def test_publish_rejects_malformed_hashtag_payloads(self):
        with patch.dict("os.environ", {"PUBLIC_BASE_URL": "https://trendpilot.example"}):
            with self.assertRaisesRegex(RuntimeError, "hashtags are not valid JSON"):
                publish_post(
                    {"caption": "A post", "hashtags": "[", "image_path": "/media/post.png"},
                    access_token="test-token",
                    ig_user_id="test-account",
                    image_url="https://trendpilot.example/media/post.png",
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
                with patch.object(app, "instagram_media_url", return_value="https://trendpilot.example/signed"):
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
                with patch.object(app, "instagram_media_url", return_value="https://trendpilot.example/signed"):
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
    def test_failed_post_without_recorded_approval_cannot_be_scheduled(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app, "DB", Path(directory) / "unapproved-failure.db"):
                app.init_db()
                with app.connect() as connection:
                    connection.execute(
                        "INSERT INTO posts(status,created_at,owner_user_id) VALUES(?,?,?)",
                        ("failed", app.now().isoformat(), "test-user"),
                    )

                with self.assertRaises(HTTPException) as error:
                    app.reschedule(
                        1,
                        {"scheduled_at": (app.now() + timedelta(days=1)).isoformat()},
                        TEST_USER,
                    )

                with app.connect() as connection:
                    row = connection.execute(
                        "SELECT status,scheduled_at FROM posts WHERE id=1"
                    ).fetchone()

            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(row["status"], "failed")
            self.assertIsNone(row["scheduled_at"])

    def test_calendar_only_contains_upcoming_posts_and_keeps_published_history(self):
        with tempfile.TemporaryDirectory() as directory:
            outputs = Path(directory) / "outputs"
            outputs.mkdir()
            for status in ("scheduled", "published", "failed"):
                Image.new("RGB", (4, 4), "red").save(outputs / f"{status}.png")
            scheduled_at = app.now() + timedelta(days=1)
            with patch.object(app, "DB", Path(directory) / "calendar-status.db"):
                with patch.object(app, "OUTPUTS", outputs):
                    app.init_db()
                    with app.connect() as connection:
                        for status in ("scheduled", "published", "failed"):
                            connection.execute(
                                """
                                INSERT INTO posts(
                                    topic,caption,hashtags,image_path,scheduled_at,
                                    status,created_at,owner_user_id,instagram_id
                                ) VALUES(?,?,?,?,?,?,?,?,?)
                                """,
                                (
                                    status.title(),
                                    "Caption",
                                    "[]",
                                    f"/media/{status}.png",
                                    scheduled_at.isoformat(),
                                    status,
                                    app.now().isoformat(),
                                    "test-user",
                                    "media-published" if status == "published" else None,
                                ),
                            )

                    calendar = app.calendar_posts(
                        scheduled_at.date().isoformat(),
                        scheduled_at.date().isoformat(),
                        TEST_USER,
                    )
                    with app.connect() as connection:
                        history = connection.execute(
                            "SELECT status,instagram_id FROM posts WHERE status='published'"
                        ).fetchone()

            self.assertEqual([post["status"] for post in calendar["posts"]], ["scheduled"])
            self.assertEqual(history["status"], "published")
            self.assertEqual(history["instagram_id"], "media-published")

    def test_auto_scheduling_distributes_10_20_and_30_approvals_across_days(self):
        fixed_now = datetime(2026, 3, 2, 6, 0, tzinfo=app.TZ)
        for count in (10, 20, 30):
            with self.subTest(count=count):
                with tempfile.TemporaryDirectory() as directory:
                    outputs = Path(directory) / "outputs"
                    outputs.mkdir()
                    Image.new("RGB", (4, 4), "red").save(outputs / "post.png")
                    with patch.object(app, "DB", Path(directory) / "queue.db"):
                        with patch.object(app, "OUTPUTS", outputs):
                            with patch.object(app, "now", return_value=fixed_now):
                                app.init_db()
                                with app.connect() as connection:
                                    for index in range(count):
                                        connection.execute(
                                            """
                                            INSERT INTO posts(
                                                topic,caption,hashtags,image_path,status,
                                                created_at,owner_user_id
                                            ) VALUES(?,?,?,?,?,?,?)
                                            """,
                                            (
                                                f"Queue topic {index}",
                                                "Caption",
                                                "[]",
                                                "/media/post.png",
                                                "pending_approval",
                                                fixed_now.isoformat(),
                                                "test-user",
                                            ),
                                        )

                                for post_id in range(1, count + 1):
                                    result = app.approve_post(post_id, TEST_USER)
                                    self.assertEqual(result["status"], "scheduled")
                                    self.assertIn(
                                        result["schedule_basis"],
                                        ("estimated_fallback", "existing_schedule",
                                         "instagram_historical_performance"),
                                    )

                                app.init_db()
                                end = (fixed_now + timedelta(days=70)).date().isoformat()
                                calendar = app.calendar_posts(
                                    fixed_now.date().isoformat(), end, TEST_USER
                                )
                                posts = calendar["posts"]
                                scheduled = [
                                    datetime.fromisoformat(post["scheduled_at"])
                                    for post in posts
                                ]
                                per_day = {}
                                for value in scheduled:
                                    per_day[value.date()] = per_day.get(value.date(), 0) + 1

                                self.assertEqual(len(posts), count)
                                self.assertEqual(len({post["scheduled_at"] for post in posts}), count)
                                self.assertEqual(per_day[fixed_now.date()], 10)
                                self.assertEqual(
                                    per_day[(fixed_now + timedelta(days=1)).date()], 3
                                )
                                self.assertTrue(all(amount <= 3 for day, amount in per_day.items()
                                                    if day > fixed_now.date() + timedelta(days=1)))
                                self.assertGreater(
                                    len({value.strftime("%H:%M") for value in scheduled}), 1
                                )
                                for day_values in (
                                    [value for value in scheduled
                                     if value.date() == day]
                                    for day in per_day
                                ):
                                    ordered = sorted(day_values)
                                self.assertTrue(all(
                                    (later - earlier).total_seconds()
                                    >= app.MIN_SCHEDULE_GAP_MINUTES * 60
                                    for earlier, later in zip(ordered, ordered[1:])
                                ))

    def test_auto_scheduling_preserves_existing_slots_and_uses_future_availability(self):
        fixed_now = datetime(2026, 3, 2, 6, 0, tzinfo=app.TZ)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app, "DB", Path(directory) / "existing.db"):
                with patch.object(app, "now", return_value=fixed_now):
                    app.init_db()
                    existing = datetime(2026, 3, 2, 14, 0, tzinfo=app.TZ)
                    with app.connect() as connection:
                        connection.execute(
                            """
                            INSERT INTO posts(
                                topic,status,scheduled_at,recommended_at,created_at,
                                owner_user_id
                            ) VALUES(?,?,?,?,?,?)
                            """,
                            (
                                "Already scheduled",
                                "scheduled",
                                existing.isoformat(),
                                existing.isoformat(),
                                fixed_now.isoformat(),
                                "test-user",
                            ),
                        )
                        connection.execute(
                            """
                            INSERT INTO posts(
                                topic,status,created_at,owner_user_id
                            ) VALUES(?,?,?,?)
                            """,
                            ("New approval", "pending_approval",
                             fixed_now.isoformat(), "test-user"),
                        )

                    result = app.approve_post(2, TEST_USER)
                    with app.connect() as connection:
                        original = connection.execute(
                            "SELECT status,scheduled_at FROM posts WHERE id=1"
                        ).fetchone()
                    scheduled = datetime.fromisoformat(result["scheduled_at"])
                    self.assertEqual(original["status"], "scheduled")
                    self.assertEqual(original["scheduled_at"], existing.isoformat())
                    self.assertNotEqual(scheduled, existing)
                    self.assertGreaterEqual(
                        abs((scheduled - existing).total_seconds()),
                        app.MIN_SCHEDULE_GAP_MINUTES * 60,
                    )

    def test_auto_scheduling_prefers_matching_historical_performance_times(self):
        fixed_now = datetime(2026, 3, 2, 6, 0, tzinfo=app.TZ)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app, "DB", Path(directory) / "analytics.db"):
                with patch.object(app, "now", return_value=fixed_now):
                    app.init_db()
                    with app.connect() as connection:
                        connection.execute(
                            """
                            INSERT INTO instagram_performance_cache(
                                owner_user_id,refreshed_at,posts_json
                            ) VALUES(?,?,?)
                            """,
                            (
                                "test-user",
                                fixed_now.isoformat(),
                                json.dumps([
                                    {
                                        "topic": "Educational guide",
                                        "category": "Education",
                                        "published_at": "2026-02-23T20:00:00+05:30",
                                        "reach": 1000,
                                        "total_interactions": 100,
                                    },
                                    {
                                        "topic": "Unrelated sale",
                                        "category": "Promotion",
                                        "published_at": "2026-02-24T13:00:00+05:30",
                                        "reach": 1,
                                        "total_interactions": 1,
                                    },
                                ]),
                            ),
                        )
                        connection.execute(
                            """
                            INSERT INTO posts(
                                topic,caption,status,created_at,owner_user_id
                            ) VALUES(?,?,?,?,?)
                            """,
                            (
                                "Educational guide",
                                "An educational guide",
                                "pending_approval",
                                fixed_now.isoformat(),
                                "test-user",
                            ),
                        )

                    slots = app.next_schedule_slots(
                        1,
                        "test-user",
                        {"topic": "Educational guide", "category": "Education"},
                    )

                    self.assertEqual(len(slots), 1)
                    self.assertEqual(slots[0].date(), fixed_now.date())
                    self.assertEqual(slots[0].hour, 20)
                    self.assertEqual(slots[0].minute, 0)
                    result = app.approve_post(1, TEST_USER)
                    self.assertEqual(
                        result["schedule_basis"], "instagram_historical_performance"
                    )

    def test_approval_schedules_post_and_repeated_approval_keeps_the_same_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            outputs = Path(directory) / "outputs"
            outputs.mkdir()
            Image.new("RGB", (4, 4), "red").save(outputs / "approval.png")
            with patch.object(app, "DB", Path(directory) / "approval.db"):
                with patch.object(app, "OUTPUTS", outputs):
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
                    result = app.approve_post(1, TEST_USER)

                with app.connect() as connection:
                    post = connection.execute(
                        "SELECT status,error FROM posts WHERE id=1"
                    ).fetchone()

            self.assertEqual(result["status"], "approved")
            self.assertEqual(post["status"], "approved")
            self.assertIn("No available schedule slots", post["error"])

    def test_rescheduling_a_post_updates_the_calendar_record(self):
        with tempfile.TemporaryDirectory() as directory:
            outputs = Path(directory) / "outputs"
            outputs.mkdir()
            Image.new("RGB", (4, 4), "blue").save(outputs / "calendar.png")
            with patch.object(app, "DB", Path(directory) / "calendar.db"):
                with patch.object(app, "OUTPUTS", outputs):
                    app.init_db()
                    scheduled = app.now() + timedelta(days=2)
                    post_date = scheduled.date().isoformat()
                    with app.connect() as connection:
                        connection.execute(
                            """
                            INSERT INTO posts(
                                topic,caption,hashtags,image_path,status,created_at,owner_user_id,approved_at
                            ) VALUES(?,?,?,?,?,?,?,?)
                            """,
                            (
                                "Calendar test",
                                "Caption #Launch #launch",
                                json.dumps(["launch", "AI"]),
                                "/media/calendar.png",
                                "approved",
                                app.now().isoformat(),
                                "test-user",
                                app.now().isoformat(),
                            ),
                        )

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
