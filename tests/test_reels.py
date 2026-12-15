import json
import io
import tempfile
import unittest
import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import app
import reels
import publisher
from fastapi import HTTPException
from fastapi import UploadFile
from PIL import Image


class ReelToolsTests(unittest.TestCase):
    def test_reel_assets_stay_about_one_topic_without_external_text_api(self):
        assets = reels.generate_reel_assets("Coastal city opens a new solar ferry terminal")
        self.assertEqual(len(assets["scenes"]), 4)
        self.assertTrue(all("solar ferry terminal" in scene["description"] for scene in assets["scenes"]))
        self.assertIn("solar ferry terminal", assets["caption"])
        self.assertIn("solar ferry terminal", assets["narration"])

    def test_video_provider_stays_lightweight_and_hardware_probe_loads_no_model(self):
        with patch.object(reels.shutil, "which", return_value=None):
            report = reels.hardware_report()
        self.assertEqual(reels.select_video_provider(report), "verified_free_ai_video")
        self.assertFalse(report["cuda_available"])
        self.assertIn("Colab", report["local_video_model"])

    def test_scene_card_is_created_locally(self):
        with tempfile.TemporaryDirectory() as directory:
            output = reels.render_scene_card("Python updates", {"description":"Compiler scene", "on_screen_text":"Safer code"}, 0,
                                             Path(directory) / "scene.png")
            with Image.open(output) as image:
                self.assertEqual(image.size, (1080, 1920))

    def test_motion_video_requires_exactly_four_generated_images(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "source.mp4"
            with self.assertRaisesRegex(ValueError, "exactly four"):
                reels.create_motion_video("Rust", [], target)
            self.assertFalse(target.exists())

    def test_actual_reel_generation_audio_and_decode(self):
        try:
            reels.ffmpeg_tools()
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scenes = []
            for index, color in enumerate(("#254b78", "#39805e", "#8b5b39", "#724b83")):
                image = root / f"image-{index}.png"
                Image.new("RGB", (512, 640), color).save(image)
                scenes.append({"image_path": str(image), "on_screen_text": "FFmpeg playback verification"})
            narration = "Here is a local TrendPilot Reel playback test. Follow for the next update."
            source = reels.create_motion_video("FFmpeg playback verification", scenes, root / "source.mp4")
            voice = reels.generate_voiceover(narration, root / "voice.wav")
            subtitles = reels.write_subtitles(narration, root / "captions.srt", min(8, reels.wav_duration(voice)))
            final = reels.process_video(source, voice, subtitles, root / "final.mp4")
            metadata = reels.validate_video(final, require_audio=True)
        self.assertEqual((metadata["width"], metadata["height"]), (1080, 1920))
        self.assertAlmostEqual(metadata["duration"], 8.0, places=2)
        self.assertTrue(metadata["audio"])

    def test_final_mux_uses_h264_aac_and_burned_subtitles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, voice, subtitles, output = [root / name for name in ("source.mp4", "voice.wav", "captions.srt", "final.mp4")]
            subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
            def fake_run(args, **kwargs):
                output.write_bytes(b"x" * 2048)
                return Mock(returncode=0, stderr="")
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(reels, "wav_duration", return_value=8.0), \
                    patch.object(reels.subprocess, "run", side_effect=fake_run) as run:
                reels.process_video(video, voice, subtitles, output)
            command = run.call_args.args[0]
            self.assertIn("libx264", command)
            self.assertIn("aac", command)
            self.assertIn("subtitles=", command[command.index("-vf") + 1])

    def test_subtitle_file_is_generated_from_narration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = reels.write_subtitles("Python keeps software safer.", Path(directory) / "captions.srt")
            content = path.read_text(encoding="utf-8-sig")
        self.assertIn("00:00:00,000 -->", content)
        self.assertIn("Python keeps software safer.", content)

    def test_video_import_checks_exact_vertical_dimensions_and_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "source.mp4"
            video.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 180)
            probe = Mock(returncode=0, stdout=json.dumps({
                "format": {"duration": "8.0"},
                "streams": [{"codec_type": "video", "width": 1080, "height": 1920}],
            }))
            decoded = Mock(returncode=0, stdout="")
            moving = Mock(returncode=0, stdout="# frame hash\n0, 0, 1, 10, aaa\n1, 1, 1, 10, bbb\n")
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(reels.subprocess, "run", side_effect=[probe, decoded, moving]):
                metadata = reels.validate_video(video)
        self.assertEqual(metadata["duration"], 8.0)
        self.assertEqual(metadata["height"], 1920)

    def test_instagram_reel_publisher_uploads_video_and_waits_for_ready_status(self):
        container = Mock(ok=True)
        container.json.return_value = {"id": "container-1"}
        state = Mock(ok=True)
        state.json.return_value = {"status_code": "FINISHED"}
        published = Mock(ok=True)
        published.json.return_value = {"id": "instagram-media-9"}
        with patch.dict("os.environ", {"META_API_VERSION": "v26.0"}), \
                patch.object(publisher.requests, "post", side_effect=[container, published]) as post, \
                patch.object(publisher.requests, "get", return_value=state):
            result = publisher.publish_post(
                {"post_type": "reel", "caption": "A Reel", "hashtags": ["Python"]},
                access_token="test-token", ig_user_id="ig-account",
                image_url="https://example.test/final.mp4",
            )
        self.assertEqual(result["instagram_id"], "instagram-media-9")
        self.assertEqual(post.call_args_list[0].kwargs["data"]["media_type"], "REELS")
        self.assertEqual(post.call_args_list[1].kwargs["data"]["creation_id"], "container-1")


class ReelWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.db_patch = patch.object(app, "DB", root / "reels.db")
        self.output_patch = patch.object(app, "OUTPUTS", root / "outputs")
        self.reel_output_patch = patch.object(app, "REEL_OUTPUTS", root / "outputs" / "reels")
        for item in (self.db_patch, self.output_patch, self.reel_output_patch):
            item.start()
            self.addCleanup(item.stop)
        app.OUTPUTS.mkdir(parents=True, exist_ok=True)
        app.init_db()
        with app.connect() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(trends)")}
            if "category" not in columns:
                connection.execute("ALTER TABLE trends ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        self.user = {"user_id": "reel-owner"}
        self.video = app._reel_folder("reel-owner", 1) / "final.mp4"
        self.video.parent.mkdir(parents=True, exist_ok=True)
        self.video.write_bytes(b"test-video")
        self.reel_id = self._insert_reel("awaiting_video")

    def _insert_reel(self, status):
        with app.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO reel_suggestions(owner_user_id,topic_key,topic,video_prompt,
                   narration,caption,hashtags,status,final_video_path,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (self.user["user_id"], f"topic-{status}", "Python developer tools",
                 "Cinematic editor scene", "Python helps teams ship safer code.",
                 "A better way to build software.", '["Python"]', status,
                 str(self.video), app.now().isoformat(), app.now().isoformat()),
            )
            return cursor.lastrowid

    def _insert_trend_and_account(self):
        with app.connect() as connection:
            connection.execute(
                """INSERT INTO trends(topic,source,url,score,discovered_at,category)
                   VALUES(?,?,?,?,?,?)""",
                ("Satellite launch delivers new climate-monitoring instruments", "test source",
                 "https://example.test/satellite-launch", 90, app.now().isoformat(),
                 "Cloud computing"),
            )
            connection.execute(
                """INSERT INTO instagram_accounts(
                   user_id,ig_user_id,username,access_token_ciphertext,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?)""",
                (self.user["user_id"], "ig-test", "reel-test", "test-token",
                 app.now().isoformat(), app.now().isoformat()),
            )

    def test_daily_reel_scheduler_converts_sqlite_rows_and_creates_reel_without_worker(self):
        self._insert_trend_and_account()
        with patch.object(app, "_reel_auto_enabled", return_value=True), \
                patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                patch.object(app, "discover_and_store"), \
                patch.object(app, "_start_reel_worker", return_value=True) as start_worker:
            app.generate_daily_reel_suggestions()

        with app.connect() as connection:
            row = connection.execute(
                "SELECT owner_user_id,topic,status FROM reel_suggestions WHERE topic=?",
                ("Satellite launch delivers new climate-monitoring instruments",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["owner_user_id"], self.user["user_id"])
        self.assertEqual(row["topic"], "Satellite launch delivers new climate-monitoring instruments")
        self.assertEqual(row["status"], "trend_discovered")
        start_worker.assert_called_once()

    def test_manual_reel_generation_converts_sqlite_rows_and_creates_reel_without_worker(self):
        self._insert_trend_and_account()
        with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                patch.object(app, "_start_reel_worker", return_value=True) as start_worker:
            result = app.start_reel_suggestion({}, self.user)

        with app.connect() as connection:
            row = connection.execute(
                "SELECT owner_user_id,topic,status FROM reel_suggestions WHERE id=?",
                (result["id"],),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["owner_user_id"], self.user["user_id"])
        self.assertEqual(row["topic"], "Satellite launch delivers new climate-monitoring instruments")
        self.assertEqual(row["status"], "trend_discovered")
        start_worker.assert_called_once()

    def test_flUX_to_ready_workflow_tracks_reel_quota_independently_and_validates_final_mp4(self):
        source_images = Path(self.directory.name) / "flux-images"
        source_images.mkdir()
        colors = ("#254b78", "#39805e", "#8b5b39", "#724b83")

        def fake_flux(prompt, topic, excluded_images=None):
            index = fake_flux.calls
            fake_flux.calls += 1
            image = source_images / f"flux-{index}.png"
            Image.new("RGB", (512, 640), colors[index]).save(image)
            return str(image)

        fake_flux.calls = 0
        with patch.object(app, "create_reel_image", side_effect=fake_flux):
            app._generate_reel_artifacts(
                self.user["user_id"], self.reel_id,
                "Coastal city opens a new solar ferry terminal", "RSS trend",
            )

        with app.connect() as connection:
            row = connection.execute(
                "SELECT status,final_video_path,scenes_json FROM reel_suggestions WHERE id=?",
                (self.reel_id,),
            ).fetchone()
        self.assertEqual(row["status"], "ready_for_review")
        self.assertTrue(Path(row["final_video_path"]).is_file())
        with app.connect() as connection:
            thumbnail = connection.execute("SELECT thumbnail_path FROM reel_suggestions WHERE id=?", (self.reel_id,)).fetchone()["thumbnail_path"]
        self.assertTrue(Path(thumbnail).is_file())
        metadata = reels.validate_video(row["final_video_path"], require_audio=True)
        self.assertEqual((metadata["width"], metadata["height"]), (1080, 1920))
        self.assertAlmostEqual(metadata["duration"], 8.0, places=2)
        self.assertEqual(len(json.loads(row["scenes_json"])), 4)
        self.assertEqual(app.daily_image_generation_status(self.user["user_id"])["generated"], 0)
        with app.connect() as connection:
            usage = connection.execute("SELECT generated_count,reserved_count FROM reel_image_generation_usage").fetchone()
        self.assertEqual((usage["generated_count"], usage["reserved_count"]), (4, 0))

    def test_legacy_graphics_cannot_be_approved_or_published(self):
        with self.assertRaises(HTTPException) as error:
            app.approve_reel_suggestion(self.reel_id, self.user)
        self.assertEqual(error.exception.status_code, 409)
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='ready_for_review' WHERE id=?", (self.reel_id,))
        with self.assertRaises(HTTPException):
            app.approve_reel_suggestion(self.reel_id, self.user)
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET provider='verified_free_ai_video' WHERE id=?", (self.reel_id,))
        result = app.approve_reel_suggestion(self.reel_id, self.user)
        self.assertEqual(result["status"], "scheduled")
        with app.connect() as connection:
            row = connection.execute(
                "SELECT r.status,r.linked_post_id,p.status AS post_status,p.post_type "
                "FROM reel_suggestions r JOIN posts p ON p.id=r.linked_post_id WHERE r.id=?",
                (self.reel_id,),
            ).fetchone()
        self.assertEqual((row["status"], row["post_status"], row["post_type"]),
                         ("scheduled", "scheduled", "reel"))

    def test_real_provider_reel_approval_schedules_in_existing_calendar(self):
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='ready_for_review',provider='verified_free_ai_video' WHERE id=?", (self.reel_id,))
        result = app.approve_reel_suggestion(self.reel_id, self.user)
        self.assertEqual(result["status"], "scheduled")
        with app.connect() as connection:
            row = connection.execute(
                "SELECT r.status,r.linked_post_id,p.status AS post_status,p.post_type "
                "FROM reel_suggestions r JOIN posts p ON p.id=r.linked_post_id WHERE r.id=?",
                (self.reel_id,),
            ).fetchone()
        self.assertEqual((row["status"], row["post_status"], row["post_type"]),
                         ("scheduled", "scheduled", "reel"))

    def test_only_approved_reel_can_be_scheduled(self):
        with self.assertRaises(HTTPException) as error:
            app.schedule_reel_suggestion(self.reel_id, {"scheduled_at": (app.now()+timedelta(days=1)).isoformat()}, self.user)
        self.assertEqual(error.exception.status_code, 409)
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='approved',provider='verified_free_ai_video' WHERE id=?", (self.reel_id,))
        scheduled = app.now() + timedelta(days=1)
        result = app.schedule_reel_suggestion(self.reel_id, {"scheduled_at": scheduled.isoformat()}, self.user)
        self.assertEqual(result["status"], "scheduled")
        with app.connect() as connection:
            post = connection.execute("SELECT post_type,status,reel_id FROM posts WHERE id=?", (result["post_id"],)).fetchone()
        self.assertEqual((post["post_type"], post["status"], post["reel_id"]), ("reel", "scheduled", self.reel_id))

    def test_rejected_reel_cannot_be_scheduled(self):
        app.reject_reel_suggestion(self.reel_id, self.user)
        with self.assertRaises(HTTPException):
            app.schedule_reel_suggestion(self.reel_id, {"scheduled_at": (app.now()+timedelta(days=1)).isoformat()}, self.user)

    def test_publish_now_rechecks_reel_approval(self):
        with app.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO posts(topic,caption,hashtags,image_path,status,created_at,owner_user_id,post_type,reel_id)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                ("Python developer tools", "Caption", '["Python"]', str(self.video), "scheduled",
                 app.now().isoformat(), self.user["user_id"], "reel", self.reel_id),
            )
            post_id = cursor.lastrowid
            connection.execute("UPDATE reel_suggestions SET linked_post_id=? WHERE id=?", (post_id, self.reel_id))
        with patch.object(app, "account_for_owner", return_value={"access_token":"test", "ig_user_id":"ig"}), \
                patch.object(app, "publish_post") as publish:
            with self.assertRaises(HTTPException) as error:
                app.publish_now_immediately(post_id, self.user)
        self.assertEqual(error.exception.status_code, 409)
        publish.assert_not_called()

    def test_scheduler_stops_if_reel_approval_is_no_longer_active(self):
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='approved',provider='verified_free_ai_video' WHERE id=?", (self.reel_id,))
        result = app.schedule_reel_suggestion(
            self.reel_id, {"scheduled_at": (app.now()+timedelta(days=1)).isoformat()}, self.user)
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='rejected' WHERE id=?", (self.reel_id,))
            connection.execute("UPDATE posts SET scheduled_at=? WHERE id=?",
                               ((app.now()-timedelta(minutes=1)).isoformat(), result["post_id"]))
        with patch.object(app, "publish_post") as publish:
            app.publish_due()
        publish.assert_not_called()

    def test_daily_trend_becomes_one_persistent_colab_job(self):
        with patch.object(app.reel_tools, "generate_reel_assets") as generate:
            reel_id = app._create_reel_prompt(self.user["user_id"], {"topic": "Kubernetes platform adds cluster observability", "source": "test"})
            duplicate = app._create_reel_prompt(self.user["user_id"], {"topic": "Kubernetes platform adds cluster observability", "source": "test"})
        self.assertIsNotNone(reel_id)
        self.assertIsNone(duplicate)
        generate.assert_not_called()
        with app.connect() as connection:
            row = connection.execute("SELECT status,video_prompt,provider FROM reel_suggestions WHERE owner_user_id=? AND topic=?",
                                     (self.user["user_id"], "Kubernetes platform adds cluster observability")).fetchone()
        self.assertEqual(row["status"], "trend_discovered")
        self.assertFalse(row["video_prompt"])

    def test_colab_job_export_and_mp4_import_contract(self):
        job = app.get_colab_reel_job(self.reel_id, self.user)
        self.assertEqual(job["requirements"], {"duration_seconds": 8, "width": 1080, "height": 1920, "format": "mp4"})
        upload = UploadFile(filename="trendpilot_reel.mp4", file=io.BytesIO(b"fake-bytes"))
        with patch.object(app.reel_tools, "validate_video", return_value={"duration":8.0,"width":1080,"height":1920}):
            result = asyncio.run(app.import_colab_reel_video(
                self.reel_id, upload, "An AI-generated update.", '["Python","AI"]',
                "Moving scene about Python.", self.reel_id, self.user,
            ))
        self.assertEqual(result["status"], "ready_for_review")
        self.assertEqual(result["video"]["hashtags"], ["Python", "AI"])
        with app.connect() as connection:
            row = connection.execute("SELECT status,provider,final_video_path FROM reel_suggestions WHERE id=?", (self.reel_id,)).fetchone()
        self.assertEqual((row["status"], row["provider"]), ("ready_for_review", "verified_free_ai_video"))
        self.assertTrue(Path(row["final_video_path"]).is_file())

    def test_import_pipeline_moves_to_ready_for_human_review(self):
        folder = app._reel_folder(self.user["user_id"], self.reel_id)
        source = folder / "source.mp4"
        source.write_bytes(b"test-mp4")
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='processing',video_path=? WHERE id=?",
                               (str(source), self.reel_id))
        voice, subtitles, final = folder / "voice.wav", folder / "subtitles.srt", folder / "final.mp4"
        with patch.object(app.reel_tools, "validate_video"), \
                patch.object(app.reel_tools, "generate_voiceover", return_value=voice), \
                patch.object(app.reel_tools, "wav_duration", return_value=6.5), \
                patch.object(app.reel_tools, "write_subtitles", return_value=subtitles), \
                patch.object(app.reel_tools, "process_video", return_value=final), \
                patch.object(app.reel_tools, "create_thumbnail", return_value=folder / "thumbnail.jpg"):
            app._process_reel_files(self.user["user_id"], self.reel_id)
        with app.connect() as connection:
            row = connection.execute("SELECT status,final_video_path FROM reel_suggestions WHERE id=?",
                                     (self.reel_id,)).fetchone()
        self.assertEqual(row["status"], "ready_for_review")
        self.assertEqual(row["final_video_path"], str(final))

    def test_recovery_releases_interrupted_reservations_and_queues_retry(self):
        old = (app.now() - timedelta(hours=1)).isoformat()
        usage_owner = "reel-cloudflare"
        run_date = app.now().astimezone(app.ZoneInfo("UTC")).date().isoformat()
        with patch.dict("os.environ", {"CLOUDFLARE_ACCOUNT_ID": usage_owner}):
            with app.connect() as connection:
                connection.execute(
                    "UPDATE reel_suggestions SET status='processing',updated_at=?,reservation_owner=?,"
                    "reservation_date=?,reserved_images=4,generated_images=2 WHERE id=?",
                    (old, usage_owner, run_date, self.reel_id),
                )
                connection.execute(
                    "INSERT INTO reel_image_generation_usage(owner_user_id,run_date,generated_count,reserved_count,updated_at) "
                    "VALUES(?,?,0,4,?)", (usage_owner, run_date, old),
                )
            self.assertEqual(app.recover_interrupted_reel_jobs(), 1)
        with app.connect() as connection:
            reel = connection.execute(
                "SELECT status,error,next_retry_at,reserved_images,reservation_owner FROM reel_suggestions WHERE id=?",
                (self.reel_id,),
            ).fetchone()
            usage = connection.execute(
                "SELECT generated_count,reserved_count FROM reel_image_generation_usage WHERE owner_user_id=? AND run_date=?",
                (usage_owner, run_date),
            ).fetchone()
        self.assertEqual(reel["status"], "failed")
        self.assertIn("automatic retry", reel["error"])
        self.assertIsNotNone(reel["next_retry_at"])
        self.assertEqual((reel["reserved_images"], reel["reservation_owner"]), (0, None))
        self.assertEqual((usage["generated_count"], usage["reserved_count"]), (2, 0))

    def test_background_worker_claims_persisted_job_and_records_attempt(self):
        def complete_job(user_id, reel_id, topic, source=""):
            with app.connect() as connection:
                connection.execute(
                    "UPDATE reel_suggestions SET status='ready_for_review',updated_at=? WHERE id=? AND owner_user_id=?",
                    (app.now().isoformat(), reel_id, user_id),
                )

        with patch.object(app, "_generate_reel_artifacts", side_effect=complete_job), \
                patch.object(app, "_reel_auto_enabled", return_value=False):
            self.assertTrue(app._start_reel_worker(
                self.user["user_id"], {"topic": "Python developer tools", "source": "test"}, self.reel_id
            ))
            deadline = app.time.monotonic() + 5
            while app.time.monotonic() < deadline:
                with app._reel_job_lock:
                    if not app._reel_jobs:
                        break
                app.time.sleep(0.01)

        with app.connect() as connection:
            row = connection.execute(
                "SELECT status,generation_attempts,next_retry_at FROM reel_suggestions WHERE id=?",
                (self.reel_id,),
            ).fetchone()
        self.assertEqual(row["status"], "ready_for_review")
        self.assertEqual(row["generation_attempts"], 1)
        self.assertIsNone(row["next_retry_at"])


if __name__ == "__main__":
    unittest.main()
