import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from PIL import Image

import app
from recommendation import analyze_performance, prompt_context, rank_trends


TEST_USER = {"user_id": "test-user"}


def write_test_image(path, color):
    Image.new("RGB", (4, 4), color).save(path)


class RecommendationAnalysisTests(unittest.TestCase):
    def test_missing_insights_remain_unavailable_instead_of_becoming_fake_metrics(self):
        analysis = analyze_performance(
            [{"topic": "A useful post", "category": "Education", "reach": None}],
            "historical_posts",
        )

        self.assertFalse(analysis["has_performance_data"])
        self.assertEqual(analysis["metrics_available"], [])
        self.assertEqual(analysis["patterns"], {})
        self.assertIn("do not claim", prompt_context(analysis))

    def test_patterns_use_only_metrics_returned_for_published_posts(self):
        analysis = analyze_performance(
            [
                {
                    "topic": "Audience Q&A",
                    "category": "Education",
                    "format": "CAROUSEL_ALBUM",
                    "hashtags": ["AskUs"],
                    "reach": 420,
                    "total_interactions": 38,
                    "likes": 30,
                    "comments": 8,
                },
                {
                    "topic": "Brand update",
                    "category": "News",
                    "format": "IMAGE",
                    "hashtags": ["Brand"],
                    "reach": None,
                    "total_interactions": None,
                    "likes": None,
                    "comments": None,
                },
            ],
            "instagram_live",
        )
        context = prompt_context(analysis)

        self.assertEqual(analysis["metrics_available"], ["reach", "total_interactions", "likes", "comments"])
        self.assertEqual(analysis["patterns"]["topics"], ["Audience Q&A"])
        self.assertIn("Education", context)
        self.assertIn("CAROUSEL_ALBUM", context)
        self.assertNotIn("420", context)
        self.assertIn("engagement_rate", analysis["derived_metrics_available"])

    def test_topic_ranking_combines_available_reach_and_views(self):
        analysis = analyze_performance(
            [
                {"topic": "Reach leader", "reach": 1000, "views": 1},
                {"topic": "Strong on both", "reach": 900, "views": 800},
                {"topic": "Views leader", "reach": 10, "views": 1000},
                {"topic": "Lower performer", "reach": 500, "views": 100},
            ],
            "instagram_live",
        )

        self.assertEqual(analysis["patterns"]["topics"][0], "Strong on both")

    def test_engagement_rate_is_derived_only_when_reach_and_all_interactions_exist(self):
        complete = analyze_performance(
            [{
                "topic": "Complete metrics",
                "reach": 100,
                "likes": 10,
                "comments": 2,
                "shares": 1,
                "saved": 2,
            }],
            "instagram_live",
        )
        incomplete = analyze_performance(
            [{
                "topic": "Partial metrics",
                "reach": 100,
                "likes": 10,
                "comments": 2,
                "shares": None,
                "saved": None,
            }],
            "instagram_live",
        )

        self.assertIn("engagement_rate", complete["derived_metrics_available"])
        self.assertEqual(incomplete["derived_metrics_available"], [])

    def test_trend_order_ignores_synthetic_popularity_scores(self):
        candidates = rank_trends([
            {"id": 1, "topic": "Older topic", "score": 99, "discovered_at": "2026-01-01"},
            {"id": 2, "topic": "Newer topic", "score": 1, "discovered_at": "2026-01-02"},
            {"id": 3, "topic": "Already used", "score": 100, "discovered_at": "2026-01-03"},
        ], excluded_topics=["Already used"])

        self.assertEqual([item["topic"] for item in candidates], ["Newer topic", "Older topic"])

    def test_instagram_post_metrics_include_only_values_returned_by_meta(self):
        media = {
            "media_type": "IMAGE",
            "media_url": "https://cdn.example/image.jpg",
            "caption": "An actual caption",
            "like_count": 12,
            "comments_count": 3,
        }
        response = {
            "data": [
                {"name": "views", "total_value": {"value": 80}},
                {"name": "reach", "total_value": {"value": 90}},
                {"name": "shares", "total_value": {"value": 4}},
                {"name": "saved", "total_value": {"value": 2}},
                {"name": "total_interactions", "total_value": {"value": 15}},
            ],
        }
        with patch.object(app, "_graph_get", return_value=(response, None)):
            result = app._instagram_media("media-id", "token", media=media)

        self.assertEqual(result["format"], "IMAGE")
        self.assertEqual(result["likes"], 12)
        self.assertEqual(result["comments"], 3)
        self.assertEqual(result["caption"], "An actual caption")
        self.assertEqual(result["insights"]["views"], 80)
        self.assertEqual(result["insights"]["reach"], 90)
        self.assertEqual(result["insights"]["shares"], 4)
        self.assertEqual(result["insights"]["saved"], 2)

    def test_graph_total_value_shape_and_follower_growth_are_parsed(self):
        response = {
            "data": [
                {"name": "views", "total_value": {"value": 123}},
                {
                    "name": "follows_and_unfollows",
                    "total_value": {
                        "value": {"follower_count": 9, "unfollower_count": 4},
                    },
                },
            ],
        }

        self.assertEqual(app._metric_value(response, "views"), 123)
        self.assertEqual(app._follower_growth_value(response), 5)

    def test_account_insight_ranges_never_exceed_meta_thirty_day_limit(self):
        start = 1_000_000
        end = start + 90 * 24 * 60 * 60 - 1

        ranges = app._insight_time_ranges(start, end)

        self.assertEqual(len(ranges), 3)
        self.assertEqual(ranges[0][0], start)
        self.assertEqual(ranges[-1][1], end)
        self.assertTrue(all(until - since <= 30 * 24 * 60 * 60 for since, until in ranges))

    def test_daily_post_performance_uses_publish_dates_and_keeps_missing_values_unavailable(self):
        published = (app.now() - timedelta(days=2)).isoformat()
        posts = [
            {
                "published_at": published,
                "likes": 5,
                "comments": 2,
                "insights": {"views": 20},
            },
            {
                "published_at": published,
                "likes": 3,
                "comments": 1,
                "insights": {},
            },
        ]

        result = app._daily_post_performance(
            posts,
            app.now() - timedelta(days=6),
            app.now(),
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["date"], published[:10])
        self.assertIsNone(result[0]["views"])
        self.assertEqual(result[0]["likes"], 8)
        self.assertEqual(result[0]["comments"], 3)

    def test_graph_errors_never_return_the_access_token(self):
        token = "test-access-token"
        response = MagicMock()
        response.ok = False
        response.status_code = 400
        response.json.return_value = {
            "error": {
                "code": 100,
                "message": f"Invalid URL with access_token={token} {token}",
            },
        }

        with patch.object(app.requests, "get", return_value=response):
            _, error = app._graph_get("account/insights", {}, token)

        self.assertNotIn(token, error)
        self.assertIn("[redacted]", error)


class SuggestedPostWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.db_patch = patch.object(app, "DB", self.root / "suggestions.db")
        self.outputs = self.root / "outputs"
        self.outputs.mkdir()
        self.outputs_patch = patch.object(app, "OUTPUTS", self.outputs)
        self.lock_patch = patch.object(app, "LOCK_FILE", self.root / "autopilot.lock")
        self.db_patch.start()
        self.outputs_patch.start()
        self.lock_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.outputs_patch.stop)
        self.addCleanup(self.lock_patch.stop)
        self.addCleanup(self.directory.cleanup)
        app.init_db()

    def _insert_suggestion(self, user_id="test-user", topic="Audience Q&A"):
        image_path = f"/media/{topic.lower().replace(' ', '-')}.png"
        write_test_image(self.outputs / Path(image_path).name, "red")
        with app.connect() as connection:
            connection.execute(
                """
                INSERT INTO suggested_posts(
                    owner_user_id,suggestion_key,topic,source_url,caption,hashtags,
                    image_path,content_category,visual_style,recommendation_reason,
                    ai_reach_potential,performance_source,performance_basis,
                    status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    user_id,
                    f"key-{topic}",
                    topic,
                    "https://trends.example/topic",
                    "A useful caption.",
                    json.dumps(["Useful", "Instagram"]),
                    image_path,
                    "Education",
                    "Documentary editorial photography",
                    "It builds on a recent audience interest.",
                    "Moderate",
                    "instagram_cached",
                    "Uses previously observed Instagram Insights.",
                    "suggested",
                    app.now().isoformat(),
                    app.now().isoformat(),
                ),
            )
            return connection.execute(
                "SELECT id FROM suggested_posts WHERE owner_user_id=? AND suggestion_key=?",
                (user_id, f"key-{topic}"),
            ).fetchone()["id"]

    def test_approval_links_and_schedules_one_existing_post_without_losing_content(self):
        suggestion_id = self._insert_suggestion()

        first = app.approve_suggestion(suggestion_id, TEST_USER)
        second = app.approve_suggestion(suggestion_id, TEST_USER)
        with app.connect() as connection:
            posts = connection.execute(
                "SELECT * FROM posts WHERE suggestion_id=? AND owner_user_id=?",
                (suggestion_id, "test-user"),
            ).fetchall()
            suggestion = connection.execute(
                "SELECT status FROM suggested_posts WHERE id=?",
                (suggestion_id,),
            ).fetchone()

        self.assertEqual(first["status"], "scheduled")
        self.assertEqual(second["post_id"], first["post_id"])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["status"], "scheduled")
        self.assertEqual(posts[0]["caption"], "A useful caption.")
        self.assertEqual(json.loads(posts[0]["hashtags"]), ["Useful", "Instagram"])
        self.assertTrue(posts[0]["image_path"].endswith("audience-q&a.png"))
        self.assertEqual(suggestion["status"], "approved")

    def test_rejecting_a_suggestion_prevents_later_approval(self):
        suggestion_id = self._insert_suggestion()

        result = app.reject_suggestion(suggestion_id, TEST_USER)
        with self.assertRaises(HTTPException) as error:
            app.approve_suggestion(suggestion_id, TEST_USER)
        with app.connect() as connection:
            suggestion = connection.execute(
                "SELECT status FROM suggested_posts WHERE id=?",
                (suggestion_id,),
            ).fetchone()
            post_count = connection.execute(
                "SELECT COUNT(*) AS n FROM posts WHERE suggestion_id=?",
                (suggestion_id,),
            ).fetchone()["n"]

        self.assertEqual(result["status"], "rejected")
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(suggestion["status"], "rejected")
        self.assertEqual(post_count, 0)

    def test_rejecting_a_scheduled_suggestion_removes_it_from_calendar(self):
        suggestion_id = self._insert_suggestion()
        approved = app.approve_suggestion(suggestion_id, TEST_USER)
        scheduled_date = app.datetime.fromisoformat(
            approved["scheduled_at"]
        ).date().isoformat()

        rejected = app.reject_suggestion(suggestion_id, TEST_USER)
        calendar = app.calendar_posts(scheduled_date, scheduled_date, TEST_USER)
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status FROM posts WHERE suggestion_id=?",
                (suggestion_id,),
            ).fetchone()

        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(post["status"], "rejected")
        self.assertEqual(calendar["posts"], [])

    def test_post_now_uses_the_existing_instagram_publisher(self):
        suggestion_id = self._insert_suggestion()
        with patch.object(app, "account_for_owner", return_value={
            "access_token": "test-token",
            "ig_user_id": "test-account",
        }):
            with patch.object(app, "signed_media_url", return_value="https://example.test/media.png"):
                with patch.object(app, "publish_post", return_value={
                    "instagram_id": "published-id",
                }) as publish:
                    with patch.object(app, "log"):
                        result = app.publish_suggestion_now(suggestion_id, TEST_USER)

        self.assertEqual(result["status"], "published")
        publish.assert_called_once()
        with app.connect() as connection:
            rows = connection.execute(
                "SELECT status,instagram_id FROM posts WHERE suggestion_id=?",
                (suggestion_id,),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "published")
        self.assertEqual(rows[0]["instagram_id"], "published-id")

    def test_post_now_can_manually_publish_a_failed_post_immediately(self):
        scheduled_at = (app.now() + timedelta(days=2)).isoformat()
        with app.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO posts(
                    topic,caption,hashtags,image_path,scheduled_at,status,error,
                    created_at,owner_user_id
                ) VALUES(?,?,?,?,?,'failed','Previous attempt failed',?,?)
                """,
                (
                    "Manual retry",
                    "A caption",
                    "[]",
                    "/media/manual.png",
                    scheduled_at,
                    app.now().isoformat(),
                    "test-user",
                ),
            )
            post_id = cursor.lastrowid

        with patch.object(app, "account_for_owner", return_value={
            "access_token": "test-token",
            "ig_user_id": "test-account",
        }):
            with patch.object(app, "signed_media_url", return_value="https://example.test/media.png"):
                with patch.object(app, "publish_post", return_value={
                    "instagram_id": "manual-published-id",
                }) as publish:
                    with patch.object(app, "log"):
                        result = app.publish_now_immediately(post_id, TEST_USER)

        self.assertEqual(result["status"], "published")
        publish.assert_called_once()
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,scheduled_at,instagram_id FROM posts WHERE id=?",
                (post_id,),
            ).fetchone()
        self.assertEqual(post["status"], "published")
        self.assertEqual(post["scheduled_at"], scheduled_at)
        self.assertEqual(post["instagram_id"], "manual-published-id")

    def test_post_now_success_is_not_overwritten_by_activity_log_failure(self):
        with app.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO posts(
                    topic,caption,hashtags,image_path,status,created_at,owner_user_id
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "Confirmed publish",
                    "A caption",
                    "[]",
                    "/media/manual.png",
                    "approved",
                    app.now().isoformat(),
                    "test-user",
                ),
            )
            post_id = cursor.lastrowid

        with patch.object(app, "account_for_owner", return_value={
            "access_token": "test-token",
            "ig_user_id": "test-account",
        }):
            with patch.object(app, "signed_media_url", return_value="https://example.test/media.png"):
                with patch.object(app, "publish_post", return_value={
                    "instagram_id": "confirmed-instagram-id",
                }):
                    with patch.object(app, "log", side_effect=RuntimeError("activity database unavailable")):
                        with patch.object(app.logger, "exception"):
                            result = app.publish_now_immediately(post_id, TEST_USER)

        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,instagram_id,published_at,error FROM posts WHERE id=?",
                (post_id,),
            ).fetchone()
        self.assertEqual(result["status"], "published")
        self.assertEqual(post["status"], "published")
        self.assertEqual(post["instagram_id"], "confirmed-instagram-id")
        self.assertTrue(post["published_at"])
        self.assertIsNone(post["error"])

    def test_post_now_cannot_claim_a_post_already_claimed_by_scheduler(self):
        with app.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO posts(
                    topic,caption,hashtags,image_path,status,created_at,owner_user_id
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "Already publishing",
                    "A caption",
                    "[]",
                    "/media/manual.png",
                    "publishing",
                    app.now().isoformat(),
                    "test-user",
                ),
            )
            post_id = cursor.lastrowid

        with patch.object(app, "account_for_owner", return_value={
            "access_token": "test-token",
            "ig_user_id": "test-account",
        }):
            with patch.object(app, "publish_post") as publish:
                with self.assertRaises(HTTPException) as error:
                    app.publish_now_immediately(post_id, TEST_USER)

        self.assertEqual(error.exception.status_code, 409)
        publish.assert_not_called()

    def test_post_now_exposes_publisher_failure_reason(self):
        with app.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO posts(
                    topic,caption,hashtags,image_path,status,created_at,owner_user_id
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "Immediate failure",
                    "A caption",
                    "[]",
                    "/media/manual.png",
                    "approved",
                    app.now().isoformat(),
                    "test-user",
                ),
            )
            post_id = cursor.lastrowid

        with patch.object(app, "account_for_owner", return_value={
            "access_token": "test-token",
            "ig_user_id": "test-account",
        }):
            with patch.object(app, "signed_media_url", return_value="https://example.test/media.png"):
                with patch.object(app, "publish_post", side_effect=RuntimeError("Meta rejected the image")):
                    with patch.object(app, "log"):
                        with self.assertRaises(HTTPException) as error:
                            app.publish_now_immediately(post_id, TEST_USER)

        self.assertEqual(error.exception.status_code, 502)
        self.assertIn("Meta rejected the image", error.exception.detail)
        with app.connect() as connection:
            post = connection.execute(
                "SELECT status,error FROM posts WHERE id=?",
                (post_id,),
            ).fetchone()
        self.assertEqual(post["status"], "failed")
        self.assertEqual(post["error"], "Meta rejected the image")

    def test_daily_suggestions_wait_until_post_generation_is_complete(self):
        run_date = app.now().date().isoformat()
        run_key = f"{run_date}:test-user"
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            connection.execute(
                """
                INSERT INTO daily_generation_runs(
                    run_date,status,run_token,started_at,updated_at,generated_count
                ) VALUES(?,?,?,?,?,0)
                """,
                (run_key, "incomplete", "token", timestamp, timestamp),
            )

        self.assertFalse(app._daily_generation_completed(run_date, "test-user"))
        with app.connect() as connection:
            connection.execute(
                "UPDATE daily_generation_runs SET status='complete' WHERE run_date=?",
                (run_key,),
            )

        self.assertTrue(app._daily_generation_completed(run_date, "test-user"))

    def test_suggestion_generation_uses_unsplash_and_preserves_attribution(self):
        generated = {
            "suggested_topic": "Fresh perspective on audience Q&A",
            "caption": "A different caption.",
            "hashtags": ["Useful", "Instagram"],
            "image_prompt": "A distinct editorial image.",
            "content_category": "Education",
            "visual_style": "Documentary editorial photography",
            "recommendation_reason": "It addresses a useful topic.",
            "reach_potential": "Moderate",
        }
        photo = {
            "photo_id": "unsplash-photo-1",
            "image_url": "https://images.unsplash.com/photo-1",
            "photographer_name": "A. Photographer",
            "photographer_url": "https://unsplash.com/@photographer",
            "source_url": "https://unsplash.com/photos/photo-1",
        }
        with patch.object(app, "generate_post", return_value=generated):
            with patch.object(
                app,
                "search_unsplash_photo",
                return_value=photo,
            ) as photo_search:
                result = app.generate_suggestion_assets(
                    "A separate useful topic",
                    "Current trend source",
                    analyze_performance([], "trends_only"),
                    "test-user",
                )

        photo_search.assert_called_once_with(
            generated["suggested_topic"],
            set(),
        )
        self.assertEqual(result["image_path"], photo["image_url"])
        self.assertEqual(result["image_source_id"], photo["photo_id"])
        self.assertEqual(result["photographer_name"], photo["photographer_name"])
        self.assertEqual(result["photographer_url"], photo["photographer_url"])
        self.assertEqual(result["image_source_url"], photo["source_url"])

    def test_suggestion_generation_fails_explicitly_when_unsplash_has_no_photo(self):
        generated = {
            "suggested_topic": "A new approach to audience questions",
            "caption": "Another unique caption.",
            "hashtags": ["Useful"],
            "image_prompt": "A distinct editorial image.",
            "content_category": "Education",
            "visual_style": "Documentary editorial photography",
            "recommendation_reason": "It addresses a useful topic.",
            "reach_potential": "Moderate",
        }
        with patch.object(app, "generate_post", return_value=generated):
            with patch.object(
                app,
                "search_unsplash_photo",
                side_effect=RuntimeError("No relevant Unsplash photo found."),
            ) as photo_search:
                with patch.object(app, "create_ai_post_image") as ai_image_generation:
                    with self.assertRaisesRegex(RuntimeError, "No relevant Unsplash photo"):
                        app.generate_suggestion_assets(
                            "A different topic",
                            "Current trend source",
                            analyze_performance([], "trends_only"),
                            "test-user",
                        )

        photo_search.assert_called_once()
        ai_image_generation.assert_not_called()

    def test_suggestion_generation_keeps_ai_text_and_recommendation_metadata(self):
        generated = {
            "suggested_topic": "A fresh angle on audience questions",
            "caption": "A useful caption.",
            "hashtags": ["Useful", "Instagram"],
            "image_prompt": "A vertical editorial image related to the topic.",
            "content_category": "Education",
            "visual_style": "Documentary editorial photography",
            "recommendation_reason": "It aligns with the supplied topic.",
            "reach_potential": "Moderate",
        }
        photo = {
            "photo_id": "unsplash-photo-2",
            "image_url": "https://images.unsplash.com/photo-2",
            "photographer_name": "A. Photographer",
            "photographer_url": "https://unsplash.com/@photographer",
            "source_url": "https://unsplash.com/photos/photo-2",
        }
        with patch.object(app, "generate_post", return_value=generated) as text_generation:
            with patch.object(
                app, "search_unsplash_photo", return_value=photo
            ) as photo_search:
                result = app.generate_suggestion_assets(
                    "A useful trend",
                    "Current trend source",
                    analyze_performance([], "trends_only"),
                    "test-user",
                )

        text_generation.assert_called_once()
        self.assertIn("recommendation_context", text_generation.call_args.kwargs)
        photo_search.assert_called_once_with(
            generated["suggested_topic"],
            set(),
        )
        self.assertEqual(result["image_path"], photo["image_url"])
        self.assertEqual(result["suggested_topic"], generated["suggested_topic"])
        self.assertEqual(result["visual_style"], "Documentary editorial photography")
        self.assertEqual(result["ai_reach_potential"], "Moderate")

    def test_stale_suggestion_generation_is_recovered_without_deleting_saved_data(self):
        run_date = app.now().date().isoformat()
        stale = (app.now() - timedelta(hours=4)).isoformat()
        suggestion_id = self._insert_suggestion()
        with app.connect() as connection:
            connection.execute(
                """
                INSERT INTO suggestion_generation_runs(
                    owner_user_id,run_date,status,started_at,updated_at,
                    generated_count,error
                ) VALUES(?,?,'running',?,?,1,NULL)
                """,
                ("test-user", run_date, stale, stale),
            )

        self.assertEqual(
            app._recover_stale_suggestion_generation_runs("test-user", run_date),
            1,
        )
        with app.connect() as connection:
            run = connection.execute(
                """
                SELECT status,generated_count,error
                FROM suggestion_generation_runs
                WHERE owner_user_id=? AND run_date=?
                """,
                ("test-user", run_date),
            ).fetchone()
            suggestion = connection.execute(
                "SELECT id FROM suggested_posts WHERE id=?",
                (suggestion_id,),
            ).fetchone()

        self.assertEqual(run["status"], "incomplete")
        self.assertEqual(run["generated_count"], 1)
        self.assertIn("preserved", run["error"])
        self.assertIsNotNone(suggestion)

    def test_starting_suggestion_generation_claims_only_one_run(self):
        with patch.object(app, "acquire_process_lock", return_value=True):
            with patch.object(app, "release_process_lock"):
                with patch.object(app.threading, "Thread") as thread:
                    self.assertTrue(app._start_suggestion_generation("test-user"))
                    self.assertFalse(app._start_suggestion_generation("test-user"))

        thread.assert_called_once()
        self.assertTrue(thread.return_value.start.called)
        with app.connect() as connection:
            run = connection.execute(
                """
                SELECT status FROM suggestion_generation_runs
                WHERE owner_user_id=? AND run_date=?
                """,
                ("test-user", app.now().date().isoformat()),
            ).fetchone()
        self.assertEqual(run["status"], "running")

    def test_generation_endpoint_reports_a_started_run(self):
        with patch.object(app, "_start_suggestion_generation", return_value=True):
            result = app.start_suggested_post_generation(TEST_USER)

        self.assertTrue(result["ok"])
        self.assertEqual(result["generation"]["status"], "running")
        self.assertIn("started", result["message"])

    def test_generation_endpoint_completes_async_run_and_returns_saved_suggestion(self):
        generated = {
            "suggested_topic": "A useful new topic angle",
            "caption": "A specific caption with a helpful takeaway.",
            "hashtags": ["Useful"],
            "image_path": "https://images.unsplash.com/photo-async",
            "image_source_id": "photo-async",
            "photographer_name": "A. Photographer",
            "photographer_url": "https://unsplash.com/@photographer",
            "image_source_url": "https://unsplash.com/photos/photo-async",
            "content_category": "Education",
            "visual_style": "Editorial photography",
            "recommendation_reason": "It addresses a timely audience need.",
            "ai_reach_potential": "Moderate",
        }
        with patch.object(app, "SUGGESTED_POST_TARGET", 1):
            with patch.object(app, "discover_and_store", return_value=[]):
                with patch.object(
                    app, "_suggestion_performance", return_value=([], "trends_only")
                ):
                    with patch.object(
                        app, "generate_suggestion_assets", return_value=generated
                    ):
                        response = app.start_suggested_post_generation(TEST_USER)
                        deadline = time.monotonic() + 10
                        run = None
                        while time.monotonic() < deadline:
                            with app.connect() as connection:
                                run = connection.execute(
                                    """
                                    SELECT status,generated_count
                                    FROM suggestion_generation_runs
                                    WHERE owner_user_id=? AND run_date=?
                                    """,
                                    ("test-user", app.now().date().isoformat()),
                                ).fetchone()
                            if run and run["status"] != "running":
                                break
                            time.sleep(0.05)

        suggestions = app.list_suggested_posts(TEST_USER)["suggestions"]
        self.assertTrue(response["ok"])
        self.assertEqual(run["status"], "complete")
        self.assertEqual(run["generated_count"], 1)
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["caption"], generated["caption"])
        self.assertEqual(
            suggestions[0]["photographer_name"],
            generated["photographer_name"],
        )

    def test_suggested_posts_api_returns_hotlinked_image_and_photographer_credit(self):
        suggestion_id = self._insert_suggestion(topic="Community gardening")
        with app.connect() as connection:
            connection.execute(
                """
                UPDATE suggested_posts
                SET image_path=?,image_source_id=?,photographer_name=?,
                    photographer_url=?,image_source_url=?
                WHERE id=?
                """,
                (
                    "https://images.unsplash.com/photo-community",
                    "photo-community",
                    "Photographer Name",
                    "https://unsplash.com/@photographer?utm_source=trendpilot_ai",
                    "https://unsplash.com/photos/community?utm_source=trendpilot_ai",
                    suggestion_id,
                ),
            )

        result = app.list_suggested_posts(TEST_USER)
        suggestion = next(
            item for item in result["suggestions"]
            if item["id"] == suggestion_id
        )

        self.assertEqual(
            suggestion["image_url"],
            "https://images.unsplash.com/photo-community",
        )
        self.assertEqual(suggestion["photographer_name"], "Photographer Name")
        self.assertIn("unsplash.com/@", suggestion["photographer_url"])
        self.assertIn("unsplash.com/photos/", suggestion["image_source_url"])


    def test_draft_generation_uses_saved_image_hashes_to_skip_duplicates(self):
        self._insert_suggestion()
        duplicate = self.outputs / "duplicate-draft.png"
        unique = self.outputs / "unique-draft.png"
        write_test_image(duplicate, "red")
        write_test_image(unique, "blue")
        generated = {
            "caption": "A unique draft caption.",
            "hashtags": ["Useful"],
            "image_prompt": "A distinct draft image.",
        }
        with patch.object(app, "generate_post", return_value=generated):
            with patch.object(
                app,
                "create_post_image",
                side_effect=[str(duplicate), str(unique)],
            ) as image_generation:
                result = app.generate_draft_assets(
                    "A useful draft topic",
                    "Current trend source",
                    user_id="test-user",
                )

        self.assertEqual(result["image_path"], "/media/unique-draft.png")
        self.assertEqual(image_generation.call_count, 2)

    def test_list_endpoint_scopes_suggestions_to_the_signed_in_account(self):
        self._insert_suggestion("test-user", "Private suggestion")
        self._insert_suggestion("other-user", "Other account suggestion")

        result = app.list_suggested_posts(TEST_USER)

        self.assertEqual(len(result["suggestions"]), 1)
        self.assertEqual(result["suggestions"][0]["topic"], "Private suggestion")
        self.assertEqual(result["suggestions"][0]["status"], "suggested")
        self.assertEqual(result["suggestions"][0]["ai_reach_potential"], "Moderate")
        self.assertEqual(
            result["suggestions"][0]["visual_style"],
            "Documentary editorial photography",
        )

    def test_invalid_images_are_excluded_from_dashboard_calendar_and_suggestions(self):
        suggestion_id = self._insert_suggestion()
        with app.connect() as connection:
            suggestion = connection.execute(
                "SELECT image_path FROM suggested_posts WHERE id=?",
                (suggestion_id,),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO posts(
                    topic,caption,hashtags,image_path,scheduled_at,status,
                    created_at,owner_user_id
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    "Broken scheduled post",
                    "Caption",
                    "[]",
                    "/media/broken.png",
                    app.now().isoformat(),
                    "scheduled",
                    app.now().isoformat(),
                    "test-user",
                ),
            )
        (self.outputs / Path(suggestion["image_path"]).name).write_bytes(b"not an image")
        (self.outputs / "broken.png").write_bytes(b"not an image")

        dashboard = app.dashboard(TEST_USER)
        calendar = app.calendar_posts(
            app.now().date().isoformat(),
            app.now().date().isoformat(),
            TEST_USER,
        )
        suggestions = app.list_suggested_posts(TEST_USER)

        self.assertEqual(dashboard["posts"], [])
        self.assertEqual(dashboard["counts"]["total"], 0)
        self.assertEqual(calendar["posts"], [])
        self.assertEqual(suggestions["suggestions"], [])

    def test_daily_suggestion_worker_persists_unique_suggestions_without_creating_posts(self):
        generated_topics = []

        def fake_generate(topic, source, analysis, user_id, variation_index=0):
            generated_topics.append(topic)
            image_name = f"generated-{len(generated_topics)}.png"
            write_test_image(self.outputs / image_name, "yellow")
            return {
                "suggested_topic": f"Fresh topic {len(generated_topics)}",
                "caption": f"Caption for {topic}",
                "hashtags": ["Useful"],
                "image_path": f"/media/{image_name}",
                "image_source_id": f"unsplash-photo-{len(generated_topics)}",
                "photographer_name": "A. Photographer",
                "photographer_url": "https://unsplash.com/@photographer",
                "image_source_url": "https://unsplash.com/photos/photo",
                "content_category": "Education",
                "visual_style": "Editorial photography",
                "recommendation_reason": "It addresses a useful topic.",
                "ai_reach_potential": "Experimental",
            }

        with patch.object(app, "SUGGESTED_POST_TARGET", 2):
            with patch.object(app, "acquire_process_lock", return_value=True):
                with patch.object(app, "release_process_lock"):
                    with patch.object(app, "discover_and_store", return_value=[]):
                        with patch.object(
                            app, "_suggestion_performance", return_value=([], "trends_only")
                        ):
                            with patch.object(
                                app, "generate_suggestion_assets", side_effect=fake_generate
                            ):
                                app._generate_suggestions_for_user("test-user")
                                app._generate_suggestions_for_user("test-user")

        with app.connect() as connection:
            suggestions = connection.execute(
                "SELECT topic,status FROM suggested_posts WHERE owner_user_id=?",
                ("test-user",),
            ).fetchall()
            posts = connection.execute(
                "SELECT COUNT(*) AS n FROM posts WHERE owner_user_id=?",
                ("test-user",),
            ).fetchone()["n"]
            run = connection.execute(
                """
                SELECT status,generated_count FROM suggestion_generation_runs
                WHERE owner_user_id=? AND run_date=?
                """,
                ("test-user", app.now().date().isoformat()),
            ).fetchone()

        self.assertEqual(len(generated_topics), 2)
        self.assertEqual(len(suggestions), 2)
        self.assertTrue(all(row["status"] == "suggested" for row in suggestions))
        self.assertEqual(posts, 0)
        self.assertEqual(run["status"], "complete")
        self.assertEqual(run["generated_count"], 2)

    def test_suggestion_worker_records_failed_and_incomplete_runs(self):
        with patch.object(app, "SUGGESTED_POST_TARGET", 1):
            with patch.object(app, "acquire_process_lock", return_value=True):
                with patch.object(app, "release_process_lock"):
                    with patch.object(app, "discover_and_store", return_value=[]):
                        with patch.object(
                            app,
                            "_suggestion_performance",
                            return_value=([], "trends_only"),
                        ):
                            with patch.object(
                                app,
                                "generate_suggestion_assets",
                                side_effect=RuntimeError("Text provider unavailable"),
                            ):
                                app._generate_suggestions_for_user("failed-user")

        generated = []

        def partial_generate(topic, source, analysis, user_id, variation_index=0):
            if generated:
                raise RuntimeError("Unsplash unavailable")
            generated.append(topic)
            return {
                "suggested_topic": "A fresh community gardening angle",
                "caption": "A useful, original caption.",
                "hashtags": ["Gardening"],
                "image_path": "https://images.unsplash.com/photo-partial",
                "image_source_id": "photo-partial",
                "photographer_name": "A. Photographer",
                "photographer_url": "https://unsplash.com/@photographer",
                "image_source_url": "https://unsplash.com/photos/photo-partial",
                "content_category": "Education",
                "visual_style": "Editorial photography",
                "recommendation_reason": "It addresses a timely question.",
                "ai_reach_potential": "Moderate",
            }

        with patch.object(app, "SUGGESTED_POST_TARGET", 2):
            with patch.object(app, "acquire_process_lock", return_value=True):
                with patch.object(app, "release_process_lock"):
                    with patch.object(app, "discover_and_store", return_value=[]):
                        with patch.object(
                            app,
                            "_suggestion_performance",
                            return_value=([], "trends_only"),
                        ):
                            with patch.object(
                                app,
                                "generate_suggestion_assets",
                                side_effect=partial_generate,
                            ):
                                app._generate_suggestions_for_user("incomplete-user")

        with app.connect() as connection:
            statuses = {
                row["owner_user_id"]: row["status"]
                for row in connection.execute(
                    """
                    SELECT owner_user_id,status
                    FROM suggestion_generation_runs
                    WHERE owner_user_id IN ('failed-user','incomplete-user')
                    """
                ).fetchall()
            }

        self.assertEqual(statuses["failed-user"], "failed")
        self.assertEqual(statuses["incomplete-user"], "incomplete")

    def test_insights_topics_are_generated_before_trend_topics(self):
        generated_seeds = []
        performance = [
            {"topic": "Audience Q&A", "reach": 150, "views": 80},
        ]

        def fake_generate(topic, source, analysis, user_id, variation_index=0):
            generated_seeds.append((topic, source))
            return {
                "suggested_topic": "A new audience Q&A format",
                "caption": "A fresh caption.",
                "hashtags": ["Useful"],
                "image_path": "/media/generated-topic.png",
                "image_source_id": "unsplash-topic-photo",
                "photographer_name": "A. Photographer",
                "photographer_url": "https://unsplash.com/@photographer",
                "image_source_url": "https://unsplash.com/photos/photo",
                "content_category": "Education",
                "visual_style": "Editorial photography",
                "recommendation_reason": "Inspired by observed performance.",
                "ai_reach_potential": "Moderate",
            }

        with patch.object(app, "SUGGESTED_POST_TARGET", 1):
            with patch.object(app, "acquire_process_lock", return_value=True):
                with patch.object(app, "release_process_lock"):
                    with patch.object(app, "discover_and_store", return_value=[]):
                        with patch.object(
                            app,
                            "_suggestion_performance",
                            return_value=(performance, "instagram_live"),
                        ):
                            with patch.object(
                                app,
                                "generate_suggestion_assets",
                                side_effect=fake_generate,
                            ):
                                app._generate_suggestions_for_user("test-user")

        self.assertEqual(generated_seeds[0][0], "Audience Q&A")
        self.assertIn("Actual Instagram Insights", generated_seeds[0][1])
        with app.connect() as connection:
            suggestion = connection.execute(
                "SELECT topic FROM suggested_posts WHERE owner_user_id=?",
                ("test-user",),
            ).fetchone()
        self.assertEqual(suggestion["topic"], "A new audience Q&A format")

    def test_cached_instagram_metrics_are_used_when_the_account_is_unavailable(self):
        with app.connect() as connection:
            connection.execute(
                """
                INSERT INTO posts(topic,caption,status,instagram_id,created_at,owner_user_id)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    "Published topic",
                    "Published caption",
                    "published",
                    "ig-media-1",
                    app.now().isoformat(),
                    "test-user",
                ),
            )
            connection.execute(
                """
                INSERT INTO instagram_performance_cache(owner_user_id,refreshed_at,posts_json)
                VALUES(?,?,?)
                """,
                (
                    "test-user",
                    app.now().isoformat(),
                    json.dumps([{
                        "topic": "Audience Q&A",
                        "category": "Education",
                        "format": "IMAGE",
                        "hashtags": ["AskUs"],
                        "reach": 150,
                        "impressions": None,
                        "views": None,
                        "total_interactions": 20,
                        "likes": 16,
                        "comments": 4,
                        "shares": None,
                        "saved": None,
                    }]),
                ),
            )

        with patch.object(
            app,
            "account_for_owner",
            side_effect=HTTPException(401, "Instagram authorization expired."),
        ):
            records, source = app._suggestion_performance("test-user")
        analysis = analyze_performance(records, source)

        self.assertEqual(source, "instagram_cached")
        self.assertEqual(records[0]["reach"], 150)
        self.assertEqual(analysis["patterns"]["topics"], ["Audience Q&A"])


if __name__ == "__main__":
    unittest.main()
