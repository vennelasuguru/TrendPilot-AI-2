import asyncio
import base64
import csv
import io
import json
import tempfile
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import app
import imagegen
from fastapi import UploadFile
from PIL import Image


class ImageGenerationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.db = root / "test.db"
        self.outputs = root / "outputs"
        self.outputs.mkdir()
        self.db_patch = patch.object(app, "DB", self.db)
        self.output_patch = patch.object(app, "OUTPUTS", self.outputs)
        self.db_patch.start()
        self.output_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.output_patch.stop)
        app.init_db()
        self.owner = "image-test-owner"
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO users(id,created_at) VALUES(?,?)",
                (self.owner, app.now().isoformat()),
            )

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _zip(filename="tp-101-solar-garden.png"):
        image_bytes = io.BytesIO()
        Image.new("RGB", (512, 640), (32, 160, 96)).save(image_bytes, format="PNG")
        manifest = io.StringIO()
        writer = csv.DictWriter(
            manifest, fieldnames=["id", "topic", "caption", "hashtags", "filename", "status"]
        )
        writer.writeheader()
        writer.writerow({
            "id": "101", "topic": "Solar garden lighting",
            "caption": "Make a welcoming garden with solar lights.",
            "hashtags": json.dumps(["Gardening", "Solar"]),
            "filename": filename, "status": "generated",
        })
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(filename, image_bytes.getvalue())
            archive.writestr("trendpilot_manifest.csv", manifest.getvalue())
        content.seek(0)
        return content

    def test_dimensions_and_bad_format(self):
        self.assertEqual(imagegen.stable_diffusion_dimensions("portrait"), (512, 640))
        self.assertEqual(imagegen.stable_diffusion_dimensions("square"), (512, 512))
        with self.assertRaises(ValueError):
            imagegen.stable_diffusion_dimensions("landscape")

    def test_flux_prompt_keeps_story_subject_and_avoids_generic_laptop_scene(self):
        prompt = imagegen._topic_specific_image_prompt(
            "Show the new electric vehicle at a charging station.",
            "Tata Motors launches new electric vehicle",
        )
        self.assertIn("Tata Motors launches new electric vehicle", prompt)
        self.assertIn("specific device, system", prompt)
        self.assertIn("Never default to a person at a laptop", prompt)
        self.assertIn("charging station", prompt)
        self.assertIn("no text, letters, logos", prompt)

    def test_cloudflare_flux_response_is_validated_and_saved_as_portrait_jpeg(self):
        raw = io.BytesIO()
        Image.new("RGB", (512, 640), (20, 80, 140)).save(raw, format="PNG")
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {
            "success": True,
            "result": {"image": base64.b64encode(raw.getvalue()).decode("ascii")},
        }
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(imagegen, "OUTPUTS", self.outputs), patch.object(
            imagegen.requests, "post", return_value=response
        ) as post:
            path = imagegen.create_post_image("Editorial image prompt", "Python release")
        self.assertTrue(Path(path).is_file())
        with Image.open(path) as saved:
            self.assertEqual(saved.format, "JPEG")
            self.assertEqual(saved.size, (512, 640))
        args, kwargs = post.call_args
        self.assertIn("@cf/black-forest-labs/flux-1-schnell", args[0])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-test")
        self.assertEqual(set(kwargs["json"]), {"prompt", "steps"})
        self.assertGreaterEqual(kwargs["json"]["steps"], 1)
        self.assertLessEqual(kwargs["json"]["steps"], 8)

    def test_cloudflare_schema_error_is_permanent_and_never_retries(self):
        response = Mock(ok=False, status_code=400)
        response.json.return_value = {
            "errors": [{"message": "Unsupported properties width, height, num_steps"}]
        }
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "never-log-this-token",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(
            imagegen.requests, "post", return_value=response
        ) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError) as error:
                imagegen.create_post_image("Prompt", "Topic")
        self.assertTrue(error.exception.permanent)
        self.assertEqual(error.exception.status_code, 400)
        self.assertNotIn("never-log-this-token", str(error.exception))
        post.assert_called_once()

    def test_cloudflare_http_400_releases_reserved_daily_quota(self):
        response = Mock(ok=False, status_code=400)
        response.json.return_value = {"errors": [{"message": "Invalid request schema"}]}
        generated = {
            "caption": "A specific useful caption.",
            "hashtags": ["Useful"],
            "image_prompt": "An editorial image.",
        }
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(app, "generate_post", return_value=generated), patch.object(
            imagegen.requests, "post", return_value=response
        ) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError):
                app.generate_draft_assets(
                    "A useful topic", "RSS", user_id=self.owner, enforce_limit=True
                )

        post.assert_called_once()
        status = app.daily_image_generation_status(self.owner)
        self.assertEqual(status["generated"], 0)
        self.assertEqual(status["reserved"], 0)

    def test_daily_automation_stops_after_first_permanent_cloudflare_error(self):
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO trends(topic,source,url,score,discovered_at,category) VALUES(?,?,?,?,?,?)",
                ("Python automation release", "RSS", "https://example.test/python", 50, app.now().isoformat(), "Programming languages"),
            )
        permanent_error = imagegen.CloudflareImageGenerationError(
            "Cloudflare image generation failed (HTTP 400): Invalid request schema",
            status_code=400,
            permanent=True,
        )
        with patch.object(app, "acquire_process_lock", return_value=True), patch.object(
            app, "release_process_lock"
        ), patch.object(app, "discover_and_store", return_value=[]), patch.object(
            app, "generate_draft_assets", side_effect=permanent_error
        ) as generate:
            app._autopilot_for_user(self.owner)

        self.assertEqual(generate.call_count, 1)
        run_date = f"{app.now().date().isoformat()}:{self.owner}"
        with app.connect() as connection:
            run = connection.execute(
                "SELECT status,generated_count,error FROM daily_generation_runs WHERE run_date=?",
                (run_date,),
            ).fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertTrue(run["error"].startswith("permanent:"))
        self.assertEqual(run["generated_count"], 0)

    def test_suggestion_automation_stops_after_daily_image_quota_is_exhausted(self):
        with patch.object(app, "acquire_process_lock", return_value=True), patch.object(
            app, "release_process_lock"
        ), patch.object(app, "discover_and_store", return_value=[]), patch.object(
            app, "_suggestion_performance", return_value=([], "trends_only")
        ), patch.object(
            app,
            "generate_suggestion_assets",
            side_effect=RuntimeError("Daily image limit reached (15/15)."),
        ) as generate, patch.object(app, "log") as activity_log:
            app._generate_suggestions_for_user(self.owner, lock_acquired=True)

        self.assertEqual(generate.call_count, 1)
        activity_log.assert_any_call(
            "suggestion_generation_paused",
            "Daily image limit reached (15/15).",
            self.owner,
        )
        run_date = app.now().date().isoformat()
        with app.connect() as connection:
            run = connection.execute(
                "SELECT status,generated_count,error FROM suggestion_generation_runs "
                "WHERE owner_user_id=? AND run_date=?",
                (self.owner, run_date),
            ).fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["generated_count"], 0)

    def test_cloudflare_quota_failure_does_not_retry_or_save_an_image(self):
        response = Mock(ok=False, status_code=429)
        response.json.return_value = {
            "errors": [{"code": 3036, "message": "Daily free allocation exhausted"}]
        }
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(imagegen.requests, "post", return_value=response) as post:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429, provider code 3036"):
                imagegen.create_post_image("Prompt", "Topic")
        self.assertEqual(post.call_count, 1)

    def test_quota_like_message_with_different_provider_code_is_not_marked_exhausted(self):
        response = Mock(ok=False, status_code=429)
        response.json.return_value = {
            "errors": [{"code": 4006, "message": "daily free allocation exhausted"}],
            "messages": [{"message": "account dashboard reports remaining usage"}],
        }
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(imagegen.requests, "post", return_value=response) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError) as error:
                imagegen.create_post_image("Prompt", "Topic")
        self.assertFalse(error.exception.permanent)
        self.assertEqual(error.exception.provider_code, 4006)
        self.assertIn("HTTP 429", str(error.exception))
        self.assertIn("dashboard reports remaining usage", str(error.exception))
        self.assertNotIn("secret-test", str(error.exception))
        post.assert_called_once()

    def test_cloudflare_temporary_capacity_error_retries_once_and_saves_real_image(self):
        raw = io.BytesIO()
        Image.new("RGB", (512, 640), (90, 40, 130)).save(raw, format="PNG")
        limited = Mock(ok=False, status_code=429)
        limited.headers = {"Retry-After": "0"}
        limited.json.return_value = {"errors": [{"code": 3040, "message": "Worker at capacity"}]}
        success = Mock(ok=True, status_code=200)
        success.json.return_value = {
            "success": True,
            "result": {"image": base64.b64encode(raw.getvalue()).decode("ascii")},
        }
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(imagegen, "OUTPUTS", self.outputs), patch.object(
            imagegen.requests, "post", side_effect=[limited, success]
        ) as post, patch.object(imagegen.time, "sleep") as sleep:
            path = imagegen.create_post_image("Prompt", "Topic")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(0.0)
        with Image.open(path) as generated:
            self.assertEqual(generated.format, "JPEG")

    def test_cloudflare_unclassified_429_is_left_retryable_by_the_job_backoff(self):
        response = Mock(ok=False, status_code=429)
        response.json.return_value = {"errors": [{"code": 9999, "message": "Rate limit"}]}
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(imagegen.requests, "post", return_value=response) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError) as error:
                imagegen.create_post_image("Prompt", "Topic")
        self.assertFalse(error.exception.permanent)
        self.assertEqual(error.exception.status_code, 429)
        post.assert_called_once()

    def test_cloudflare_invalid_credentials_fail_once_without_exposing_token(self):
        response = Mock(ok=False, status_code=401)
        response.json.return_value = {"errors": [{"code": 10000, "message": "invalid token secret-token"}]}
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-token",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(imagegen.requests, "post", return_value=response) as post:
            with self.assertRaises(imagegen.CloudflareImageGenerationError) as error:
                imagegen.create_post_image("Prompt", "Topic")
        self.assertIn("rejected the configured API token", str(error.exception))
        self.assertNotIn("secret-token", str(error.exception))
        post.assert_called_once()

    def test_paid_and_local_image_providers_are_rejected(self):
        with patch.dict("os.environ", {"IMAGE_PROVIDER": "openai"}):
            with self.assertRaisesRegex(RuntimeError, "restricted to Cloudflare"):
                imagegen.create_post_image("Prompt", "Topic")

    def test_zip_import_replaces_matching_draft_and_clears_schedule(self):
        created = app.now().isoformat()
        with app.connect() as connection:
            connection.execute(
                """INSERT INTO posts(id,topic,caption,hashtags,image_path,scheduled_at,
                   status,created_at,owner_user_id) VALUES(?,?,?,?,?,?,?,?,?)""",
                (101, "Solar garden lighting", "Draft caption", "[]", "", created,
                 "scheduled", created, self.owner),
            )
        upload = UploadFile(filename="generated.zip", file=self._zip())
        result = asyncio.run(app.import_generated_image_zip(upload, {"user_id": self.owner}))
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["posts"][0]["action"], "replaced")
        with app.connect() as connection:
            row = connection.execute(
                "SELECT * FROM posts WHERE id=101 AND owner_user_id=?", (self.owner,)
            ).fetchone()
        self.assertEqual(row["status"], "pending_approval")
        self.assertIsNone(row["scheduled_at"])
        self.assertEqual(row["caption"], "Make a welcoming garden with solar lights.")
        saved = self.outputs / Path(row["image_path"]).name
        self.assertTrue(saved.is_file())
        with Image.open(saved) as image:
            self.assertEqual(image.size, (512, 640))
        status = app.daily_image_generation_status(self.owner)
        self.assertEqual(status["target"], 15)
        self.assertEqual(status["generated"], 1)
        self.assertEqual(status["remaining"], 14)
        with app.connect() as connection:
            connection.execute("UPDATE posts SET status='rejected' WHERE id=101")
        upload_again = UploadFile(filename="replacement.zip", file=self._zip())
        asyncio.run(app.import_generated_image_zip(upload_again, {"user_id": self.owner}))
        with app.connect() as connection:
            reimported = connection.execute("SELECT status FROM posts WHERE id=101").fetchone()
        self.assertEqual(reimported["status"], "pending_approval")
        self.assertEqual(app.daily_image_generation_status(self.owner)["generated"], 1)

    def test_invalid_zip_is_rejected_without_counting(self):
        bad = UploadFile(filename="bad.zip", file=io.BytesIO(b"not a zip"))
        with self.assertRaises(Exception):
            asyncio.run(app.import_generated_image_zip(bad, {"user_id": self.owner}))
        status = app.daily_image_generation_status(self.owner)
        self.assertEqual(status["generated"], 0)

    def test_daily_quota_reservation_cannot_exceed_15(self):
        run_date = app.reserve_daily_image_generation(self.owner, 15)
        with self.assertRaisesRegex(RuntimeError, "Daily image limit"):
            app.reserve_daily_image_generation(self.owner, 1)
        app.complete_daily_image_generation(self.owner, run_date, reserved_count=15, succeeded=15)
        status = app.daily_image_generation_status(self.owner)
        self.assertEqual(status["remaining"], 0)

    def test_completed_image_generation_invalidates_cached_dashboard_counter(self):
        run_date = app.reserve_daily_image_generation(self.owner, 1)
        cache_key = f"{self.owner}:primary-account"
        app._write_dashboard_cache(cache_key, {"daily_image_usage": {"generated": 0}})
        self.assertIsNotNone(app._get_dashboard_cache(cache_key))

        app.complete_daily_image_generation(self.owner, run_date, succeeded=1)

        self.assertIsNone(app._get_dashboard_cache(cache_key))
        self.assertEqual(app.daily_image_generation_status(self.owner)["generated"], 1)

    def test_successful_image_generation_automatically_starts_suggestions_after_daily_run(self):
        raw = io.BytesIO()
        Image.new("RGB", (512, 640), (30, 90, 150)).save(raw, format="PNG")
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {
            "success": True,
            "result": {"image": base64.b64encode(raw.getvalue()).decode("ascii")},
        }
        generated = {
            "caption": "A specific image caption.",
            "hashtags": ["Useful"],
            "image_prompt": "An editorial image.",
        }
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO instagram_accounts(user_id,ig_user_id,username,access_token_ciphertext,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (self.owner, "ig-test", "image-test", "ciphertext", app.now().isoformat(), app.now().isoformat()),
            )
        with patch.dict("os.environ", {
            "CLOUDFLARE_ACCOUNT_ID": "account-test",
            "CLOUDFLARE_API_TOKEN": "secret-test",
            "IMAGE_PROVIDER": "cloudflare",
        }), patch.object(app, "generate_post", return_value=generated), patch.object(
            imagegen.requests, "post", return_value=response
        ):
            app.generate_draft_assets(
                "A useful topic", "RSS", user_id=self.owner, enforce_limit=True
            )

        self.assertEqual(app.daily_image_generation_status(self.owner)["generated"], 1)
        with patch.object(app, "authenticated_account_user_ids", return_value=[self.owner]), \
             patch.object(app, "_autopilot_for_user"), patch.object(
            app, "_daily_generation_completed", return_value=True
        ), patch.object(app, "_generate_suggestions_for_user") as suggestions, patch.object(
            app, "generate_daily_reel_suggestions"
        ) as reels:
            app.autopilot()
        suggestions.assert_called_once_with(self.owner)
        reels.assert_called_once_with()

    def test_quota_date_changes_at_next_local_day(self):
        run_date = app.reserve_daily_image_generation(self.owner, 1)
        app.complete_daily_image_generation(self.owner, run_date, succeeded=1)
        next_day = app.now() + timedelta(days=1)
        with patch.object(app, "now", return_value=next_day):
            status = app.daily_image_generation_status(self.owner)
        self.assertEqual(status["generated"], 0)
        self.assertEqual(status["remaining"], 15)


if __name__ == "__main__":
    unittest.main()
