import json
import io
import tempfile
import unittest
import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch
import pytest

import app
import authentication
import reels
import publisher
from fastapi import HTTPException
from fastapi import UploadFile
from PIL import Image


@pytest.mark.no_postgres_fixture
class ReelToolsTests(unittest.TestCase):
    def test_hardware_report_reuses_short_lived_probe_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            reels, "_collect_hardware_report", return_value={"gpu": "test-gpu"}
        ) as collect:
            first = reels.hardware_report(directory)
            second = reels.hardware_report(directory)
        self.assertEqual(first, second)
        collect.assert_called_once_with(directory)

    def test_reel_assets_generate_topic_specific_explanations_for_multiple_topics(self):
        topics = (
            ("PostgreSQL adds vector indexing", "Vector indexes speed similarity search over embeddings."),
            ("Kubernetes improves workload autoscaling", "Autoscaling changes replica counts based on resource demand."),
            ("Python introduces a faster interpreter", "Interpreter optimizations can reduce execution overhead."),
        )
        for topic, detail in topics:
            narration = (f"{topic} describes a specific change in software systems. {detail} "
                         "Teams can evaluate it with representative workloads and compare results against their current setup. "
                         "For example, a database team can benchmark a search query before and after enabling the feature. "
                         "The practical effect depends on configuration, workload, and version. "
                         "This gives engineers a concrete way to decide whether the change fits their needs. "
                         "A careful rollout starts in a test environment, checks resource use, and verifies behavior with real application data. "
                         "That comparison helps teams understand the tradeoffs before they change production systems.")
            data = {"narration": narration, "caption": f"An explanation of {topic}.", "hashtags": ["Software"],
                    "scenes": [{"description": f"{topic} scene {i}", "image_prompt": f"Specific {topic} visual, shot {i}",
                                "on_screen_text": f"{topic} detail {i}"} for i in range(4)]}
            response = Mock(); response.json.return_value = {"choices": [{"message": {"content": json.dumps(data)}}]}
            with patch.dict(reels.os.environ, {"AI_API_KEY": "test-key"}), patch.object(reels.requests, "post", return_value=response):
                assets = reels.generate_reel_assets(topic, detail)
            self.assertEqual(len(assets["scenes"]), 4)
            self.assertIn(detail, assets["narration"])
            self.assertNotIn("?", assets["narration"])
            self.assertIn(topic, assets["caption"])

    def test_video_provider_stays_lightweight_and_hardware_probe_loads_no_model(self):
        with patch.object(reels.shutil, "which", return_value=None):
            report = reels.hardware_report()
        self.assertEqual(reels.select_video_provider(report), "local_flux_ffmpeg_motion")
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
            with self.assertRaisesRegex(ValueError, "three or four"):
                reels.create_motion_video("Rust", [], target)
            self.assertFalse(target.exists())

    def test_renderer_accepts_three_valid_images(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scenes = []
            for index in range(3):
                path = root / f"scene-{index}.png"
                Image.new("RGB", (320, 400), (index * 20, 40, 60)).save(path)
                scenes.append({"image_path": str(path)})
            output = root / "source.mp4"
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                 patch.object(reels.subprocess, "run", side_effect=reels.subprocess.TimeoutExpired("ffmpeg", 300)), \
                 patch.object(reels, "validate_video"):
                with self.assertRaisesRegex(RuntimeError, "partial output removed"):
                    reels.create_motion_video("Topic", scenes, output)
            self.assertFalse(output.exists())

    def test_renderer_timeout_is_bounded_below_render_platform_limit(self):
        self.assertLessEqual(reels.FFMPEG_RENDER_TIMEOUT, 600)

    def test_ai_script_accepts_three_scenes_after_gemini_503_retry(self):
        narration = " ".join(["This factual explanation describes the product and its practical effect for teams."] * 18)
        data = {"narration": narration, "caption": "Specific update", "hashtags": ["Technology"],
                "scenes": [{"description": f"Scene {index}", "image_prompt": f"Visual {index}",
                            "on_screen_text": "A detail"} for index in range(3)]}
        failed = Mock(status_code=503, headers={"Retry-After": "2"})
        failed.raise_for_status.side_effect = reels.requests.HTTPError("503")
        success = Mock(status_code=200, headers={})
        success.json.return_value = {"choices": [{"message": {"content": json.dumps(data)}}]}
        with patch.dict(reels.os.environ, {"AI_API_KEY": "test-key", "AI_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai"}), \
             patch.object(reels.requests, "post", side_effect=[failed, success]) as post, \
             patch.object(reels.time, "sleep") as sleep:
            assets = reels.generate_reel_assets("A technology change")
        self.assertEqual(len(assets["scenes"]), 3)
        post.assert_called_with(post.call_args.args[0], headers=post.call_args.kwargs["headers"],
                                json=post.call_args.kwargs["json"], timeout=(10, 60))
        sleep.assert_called_once_with(2.0)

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
            with patch.dict(reels.os.environ, {"REEL_TTS_PROVIDER": "offline"}):
                voice = reels.generate_voiceover(narration, root / "voice.wav")
            narration_duration = reels.wav_duration(voice)
            subtitles = reels.write_subtitles(narration, root / "captions.srt", narration_duration)
            final = reels.process_video(source, voice, subtitles, root / "final.mp4")
            metadata = reels.validate_video(final, require_audio=True)
        self.assertEqual((metadata["width"], metadata["height"]), (1080, 1920))
        self.assertAlmostEqual(metadata["duration"], narration_duration, delta=0.15)
        self.assertTrue(metadata["audio"])

    def test_complete_voice_and_video_sync_for_short_medium_and_long_reels(self):
        try:
            reels.ffmpeg_tools()
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            colors = ("#254b78", "#39805e", "#8b5b39", "#724b83")
            scenes = []
            for index, color in enumerate(colors):
                image = root / f"scene-{index}.png"
                Image.new("RGB", (512, 640), color).save(image)
                scenes.append({"image_path": str(image), "on_screen_text": f"Scene {index + 1}"})

            examples = (
                ("short", "A brief update. Here is what changed."),
                ("medium15", "A developing story has new details for viewers to understand. " * 3),
                ("medium20", "A developing story has new details for viewers to understand. " * 4),
                ("long30", "A longer report explains the context, the people affected, and what may happen next. " * 4),
            )
            durations = {}
            for label, narration in examples:
                with patch.dict(reels.os.environ, {"REEL_TTS_PROVIDER": "offline"}):
                    voice = reels.generate_voiceover(narration, root / f"{label}-voice.wav")
                voice_duration = reels.wav_duration(voice)
                subtitles = reels.write_subtitles(narration, root / f"{label}.srt", voice_duration)
                source = reels.create_motion_video(
                    "Narration synchronized sample", scenes, root / f"{label}-source.mp4", duration=voice_duration,
                )
                final = reels.process_video(source, voice, subtitles, root / f"{label}-final.mp4")
                metadata = reels.validate_video(final, require_audio=True)
                self.assertAlmostEqual(metadata["duration"], voice_duration, delta=0.15)
                self.assertIsNotNone(metadata["audio_duration"])
                self.assertGreaterEqual(metadata["audio_duration"] + 0.1, voice_duration)
                durations[label] = metadata["duration"]

            self.assertLess(durations["short"], durations["medium15"])
            self.assertLess(durations["medium15"], durations["medium20"])
            self.assertLess(durations["medium20"], durations["long30"])
            self.assertGreaterEqual(durations["medium15"], 12.0)
            self.assertLess(durations["medium15"], 20.0)
            self.assertGreaterEqual(durations["medium20"], 16.0)
            self.assertGreaterEqual(durations["long30"], 20.0)
            self.assertLessEqual(durations["long30"], 40.0)

    def test_final_mux_uses_h264_aac_and_burned_subtitles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, voice, subtitles, output = [root / name for name in ("source.mp4", "voice.wav", "captions.srt", "final.mp4")]
            video.write_bytes(b"source")
            voice.write_bytes(b"voice")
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
            self.assertIn("subtitles=", command[command.index("-filter_complex") + 1])

    def test_subtitle_file_is_generated_from_narration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = reels.write_subtitles("Python keeps software safer.", Path(directory) / "captions.srt")
            content = path.read_text(encoding="utf-8-sig")
        self.assertIn("00:00:00,000 -->", content)
        self.assertIn("Python keeps software safer.", content)

    def test_neural_tts_defaults_to_conversational_american_male_voice(self):
        with patch.dict(reels.os.environ, {}, clear=False):
            reels.os.environ.pop("REEL_TTS_VOICE", None)
            reels.os.environ.pop("REEL_TTS_RATE", None)
            reels.os.environ.pop("REEL_TTS_PITCH", None)
            voice, rate, pitch = reels._edge_tts_config()
        self.assertEqual(voice, "en-US-AndrewMultilingualNeural")
        self.assertEqual(rate, "-4%")
        self.assertEqual(pitch, "-2Hz")

    def test_subtitles_use_real_neural_tts_timings_when_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timings = root / "voiceover.timings.json"
            timings.write_text(json.dumps({
                "voice": "en-US-AndrewMultilingualNeural",
                "boundaries": [
                    {"type": "SentenceBoundary", "start": 0.1, "end": 2.4, "text": "Neural speech sounds natural."},
                    {"type": "SentenceBoundary", "start": 2.5, "end": 4.8, "text": "Captions stay in sync."},
                ],
            }), encoding="utf-8")
            srt = reels.write_subtitles(
                "Neural speech sounds natural. Captions stay in sync.",
                root / "subtitles.srt",
                duration=5.0,
                timings_path=timings,
            )
            content = srt.read_text(encoding="utf-8-sig")
        self.assertIn("00:00:00,100 -->", content)
        self.assertIn("00:00:02,500 -->", content)
        self.assertIn("Captions stay in sync.", content)

    def test_final_mux_preserves_voice_level_with_normalize_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, voice, subtitles, output = [root / name for name in ("source.mp4", "voice.wav", "captions.srt", "final.mp4")]
            video.write_bytes(b"source")
            voice.write_bytes(b"voice")
            subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
            def fake_run(args, **kwargs):
                output.write_bytes(b"x" * 2048)
                return Mock(returncode=0, stderr="")
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(reels, "wav_duration", return_value=8.0), \
                    patch.object(reels.subprocess, "run", side_effect=fake_run) as run:
                reels.process_video(video, voice, subtitles, output)
            filter_complex = run.call_args.args[0][run.call_args.args[0].index("-filter_complex") + 1]
            self.assertIn("normalize=0", filter_complex)
            self.assertIn("volume=0.06", filter_complex)

    def test_pronunciation_normalization_handles_tech_terms(self):
        cleaned = reels._normalize_narration_for_speech(
            "A.I. and K8s pipelines use CI/CD, e.g. automated tests vs. manual checks."
        )
        self.assertIn("AI", cleaned)
        self.assertIn("Kubernetes", cleaned)
        self.assertIn("C I, C D", cleaned)
        self.assertIn("for example", cleaned)
        self.assertIn("versus", cleaned)

    def test_subtitles_restore_punctuation_from_original_narration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timings = root / "voiceover.timings.json"
            timings.write_text(json.dumps({
                "voice": "en-US-AndrewMultilingualNeural",
                "boundaries": [
                    {"type": "WordBoundary", "start": 0.1, "end": 0.4, "text": "Cloud"},
                    {"type": "WordBoundary", "start": 0.4, "end": 0.8, "text": "scales"},
                    {"type": "WordBoundary", "start": 0.9, "end": 1.2, "text": "Security"},
                    {"type": "WordBoundary", "start": 1.2, "end": 1.6, "text": "protects"},
                ],
            }), encoding="utf-8")
            srt = reels.write_subtitles(
                "Cloud scales. Security protects.",
                root / "subtitles.srt",
                duration=2.0,
                timings_path=timings,
            )
            content = srt.read_text(encoding="utf-8-sig")
        self.assertIn("Cloud scales.", content)
        self.assertIn("Security protects.", content)

    def test_compress_video_retains_original_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "final.mp4"
            original_bytes = b"\x00\x00\x00\x18ftypisom" + b"a" * 4096
            video.write_bytes(original_bytes)
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(reels.subprocess, "run", return_value=Mock(returncode=1, stderr="encode error")):
                result = reels.compress_video(video, crf=23, preset="slow")
            self.assertEqual(result, video)
            self.assertEqual(video.read_bytes(), original_bytes)

    def test_video_import_checks_exact_vertical_dimensions_and_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "source.mp4"
            video.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 180)
            probe = Mock(returncode=0, stdout=json.dumps({
                "format": {"duration": "8.0"},
                "streams": [{"codec_type": "video", "width": 1080, "height": 1920}],
            }))
            moving = Mock(returncode=0, stdout="# frame hash\n0, 0, 1, 10, aaa\n1, 1, 1, 10, bbb\n")
            with patch.object(reels, "ffmpeg_tools", return_value=("ffmpeg", "ffprobe")), \
                    patch.object(reels.subprocess, "run", side_effect=[probe, moving]):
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
        with patch.dict("os.environ", {"META_API_VERSION": "v26.0", "PUBLIC_BASE_URL": "https://example.test"}), \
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
            if not app.USE_POSTGRES:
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
                   VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (self.user["user_id"], f"topic-{status}", "Python developer tools",
                 "Cinematic editor scene", "Python helps teams ship safer code.",
                 "A better way to build software.", '["Python"]', status,
                 str(self.video), app.now().isoformat(), app.now().isoformat()),
            )
            return cursor.fetchone()["id"]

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
            # Automatic Reel generation follows the authorized account, so the
            # scheduler needs a live session for this owner.
            authentication.create_session(connection, self.user["user_id"])

    def test_daily_reel_quota_is_three_and_fourth_manual_request_is_blocked(self):
        self.assertEqual(app.DAILY_IMAGE_LIMIT, 15)
        with patch.object(app, "REEL_DAILY_TARGET", 3):
            self._insert_reel("daily-cap-two")
            self._insert_reel("daily-cap-three")
            with patch.object(app, "_reel_generation_status", return_value=(True, "ready")):
                with self.assertRaises(HTTPException) as error:
                    app.start_reel_suggestion({"topic": "Fourth daily Reel"}, self.user)
            self.assertEqual(error.exception.status_code, 429)
            self.assertIn("daily reset", error.exception.detail)
            self.assertEqual(app._reels_created_today(self.user["user_id"]), 3)

    def test_failed_reel_and_its_retry_keep_the_same_daily_quota_slot(self):
        with app.connect() as connection:
            connection.execute(
                "UPDATE reel_suggestions SET status='failed' WHERE id=?",
                (self.reel_id,),
            )
        reel_id = self.reel_id
        self._insert_reel("failed-daily-slot-two")
        self._insert_reel("failed-daily-slot-three")
        self.assertEqual(app._reels_created_today(self.user["user_id"]), 3)
        with patch.object(app, "_start_reel_worker", return_value=True) as start_worker:
            result = app.regenerate_reel(reel_id, self.user)
        self.assertEqual(result["status"], "trend_discovered")
        self.assertEqual(app._reels_created_today(self.user["user_id"]), 3)
        with app.connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) AS n FROM reel_suggestions WHERE owner_user_id=?",
                (self.user["user_id"],),
            ).fetchone()["n"]
        self.assertEqual(count, 3)
        start_worker.assert_called_once()

    def test_reel_suggestions_api_reports_daily_count_and_limit(self):
        with patch.object(app, "REEL_DAILY_TARGET", 3), \
                patch.object(app, "_reel_generation_status", return_value=(True, "ready")):
            result = app.list_reel_suggestions(self.user)
        self.assertEqual(result["daily_target"], 3)
        self.assertEqual(result["daily_count"], 1)

    def test_reel_list_view_defers_missing_media_restore_until_media_request(self):
        reel_id = 9876
        folder = app._reel_folder(self.user["user_id"], reel_id)
        row = {
            "id": reel_id,
            "owner_user_id": self.user["user_id"],
            "status": "ready_for_review",
            "provider": "local_flux_ffmpeg_motion",
            "hashtags": '["Python"]',
            "scenes_json": "[]",
            "final_video_path": str(folder / "final.mp4"),
            "thumbnail_path": str(folder / "thumbnail.jpg"),
        }
        with patch.object(app.media_storage, "ensure_local") as restore, patch.object(
            app.reel_tools, "probe_video_duration"
        ) as probe:
            result = app._reel_view(row, self.user["user_id"])
        restore.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(result["video_url"], f"/api/reel-suggestions/{reel_id}/video?kind=final")
        self.assertEqual(result["thumbnail_url"], f"/api/reel-suggestions/{reel_id}/video?kind=thumbnail")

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

    def test_daily_reel_scheduler_skips_accounts_without_an_authenticated_session(self):
        self._insert_trend_and_account()
        with app.connect() as connection:
            connection.execute("DELETE FROM auth_sessions")
        with patch.object(app, "_reel_auto_enabled", return_value=True), \
                patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                patch.object(app, "discover_and_store"), \
                patch.object(app, "_start_reel_worker", return_value=True) as start_worker:
            app.generate_daily_reel_suggestions()

        start_worker.assert_not_called()
        with app.connect() as connection:
            rows = connection.execute(
                "SELECT COUNT(*) AS n FROM reel_suggestions WHERE topic=?",
                ("Satellite launch delivers new climate-monitoring instruments",),
            ).fetchone()
        self.assertEqual(rows["n"], 0)

    def test_daily_reel_scheduler_fills_three_slots_and_never_creates_a_fourth(self):
        self._insert_trend_and_account()
        with app.connect() as connection:
            for index, topic in enumerate(("Ocean mapping mission", "Desert solar research", "Forest restoration data", "Arctic weather sensors")):
                connection.execute(
                    "INSERT INTO trends(topic,source,url,score,discovered_at,category) VALUES(?,?,?,?,?,?)",
                    (topic, "test source", f"https://example.test/trend-{index}", 90,
                     app.now().isoformat(), "Technology"),
                )
            trends = [dict(row) for row in connection.execute("SELECT * FROM trends ORDER BY id")]
        with patch.object(app, "REEL_DAILY_TARGET", 3), \
                patch.object(app, "_reel_auto_enabled", return_value=True), \
                patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                patch.object(app, "discover_and_store"), \
                patch.object(app, "diversify_topics", return_value=trends), \
                patch.object(app, "_start_reel_worker", return_value=True) as start_worker:
            app.generate_daily_reel_suggestions()
        self.assertEqual(start_worker.call_count, 2)
        self.assertEqual(app._reels_created_today(self.user["user_id"]), 3)

    def test_manual_reel_generation_converts_sqlite_rows_and_creates_reel_without_worker(self):
        self._insert_trend_and_account()
        try:
            with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                    patch.object(app.threading, "Thread") as thread_cls:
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
            thread_cls.assert_called_once()
            self.assertIs(thread_cls.call_args.kwargs["target"], app._run_reel_batch_worker)
            thread_cls.return_value.start.assert_called_once()
        finally:
            with app._manual_reel_batch_lock:
                app._manual_reel_batch_active.discard(self.user["user_id"])
                app._manual_reel_batches.pop(self.user["user_id"], None)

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
        topic = "Coastal city opens a new solar ferry terminal"
        narration = ("A solar ferry terminal combines shore-based charging with passenger services. "
                     "Ferries can connect to charging equipment while docked, allowing batteries to recharge between trips. "
                     "The charging schedule must match vessel routes, energy demand, and the time available at each stop. "
                     "For example, operators can coordinate charging during regular passenger boarding rather than adding a separate long stop. "
                     "This approach can reduce reliance on onboard fuel when the electricity supply is low carbon. "
                     "The real benefit depends on the grid, vessel design, and operating pattern. "
                     "Planning those pieces together determines whether an electric ferry service works reliably.")
        assets = {"narration": narration, "caption": topic, "hashtags": ["Ferries"], "video_prompt": topic,
                  "scenes": [{"description": f"Solar ferry terminal scene {i}", "image_prompt": f"Photorealistic solar ferry terminal view {i}"} for i in range(4)]}
        with patch.object(app.reel_tools, "generate_reel_assets", return_value=assets), \
                patch.object(app, "_reel_generation_status", return_value=(True, "")), \
                patch.object(app, "create_reel_image", side_effect=fake_flux):
            app._generate_reel_artifacts(
                self.user["user_id"], self.reel_id,
                "Coastal city opens a new solar ferry terminal", "RSS trend",
            )

        with app.connect() as connection:
            row = connection.execute(
                "SELECT * FROM reel_suggestions WHERE id=?",
                (self.reel_id,),
            ).fetchone()
        self.assertEqual(row["status"], "ready_for_review")
        self.assertEqual(row["provider"], "local_flux_ffmpeg_motion")
        self.assertTrue(Path(row["final_video_path"]).is_file())
        preview = app._reel_view(dict(row), self.user["user_id"])
        self.assertTrue(preview["video_url"].endswith("/video?kind=final"))
        with app.connect() as connection:
            thumbnail = connection.execute("SELECT thumbnail_path FROM reel_suggestions WHERE id=?", (self.reel_id,)).fetchone()["thumbnail_path"]
        self.assertTrue(Path(thumbnail).is_file())
        metadata = reels.validate_video(row["final_video_path"], require_audio=True)
        self.assertEqual((metadata["width"], metadata["height"]), (1080, 1920))
        self.assertGreater(metadata["duration"], 0)
        self.assertEqual(len(json.loads(row["scenes_json"])), 4)
        self.assertEqual(app.daily_image_generation_status(self.user["user_id"])["generated"], 0)
        with app.connect() as connection:
            usage = connection.execute("SELECT generated_count,reserved_count FROM reel_image_generation_usage").fetchone()
        self.assertEqual((usage["generated_count"], usage["reserved_count"]), (4, 0))

    def test_three_scene_retry_preserves_successful_flux_image_and_generates_only_missing(self):
        topic = "Coastal city opens a solar ferry terminal"
        assets = {"narration": "A factual explanation of how the solar ferry terminal works for passengers and operators. " * 8,
                  "caption": topic, "hashtags": ["Ferries"], "video_prompt": topic,
                  "scenes": [{"description": f"Scene {i}", "image_prompt": f"Specific ferry scene {i}"}
                             for i in range(3)]}
        generated = []

        class PermanentProviderError(RuntimeError):
            permanent = True

        def fail_after_first(prompt, selected_topic):
            if not generated:
                image = Path(self.directory.name) / "preserved.png"
                Image.new("RGB", (512, 640), "navy").save(image)
                generated.append(image)
                return str(image)
            raise PermanentProviderError("temporary provider response")

        with patch.object(app.reel_tools, "generate_reel_assets", return_value=assets), \
             patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app, "create_reel_image", side_effect=fail_after_first):
            with self.assertRaisesRegex(RuntimeError, "temporary provider response"):
                app._generate_reel_artifacts(self.user["user_id"], self.reel_id, topic)

        with app.connect() as connection:
            saved = connection.execute("SELECT scenes_json FROM reel_suggestions WHERE id=?", (self.reel_id,)).fetchone()
        preserved_path = json.loads(saved["scenes_json"])[0]["image_path"]
        self.assertTrue(Path(preserved_path).is_file())
        generated.clear()

        def generate_missing(prompt, selected_topic):
            image = Path(self.directory.name) / f"missing-{len(generated)}.png"
            Image.new("RGB", (512, 640), (30 + len(generated), 70, 90)).save(image)
            generated.append(image)
            return str(image)

        folder = app._reel_folder(self.user["user_id"], self.reel_id)
        def make_source(selected_topic, scenes, output, duration):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"source video")
            return output

        with patch.object(app.reel_tools, "generate_reel_assets", return_value=assets), \
             patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app, "create_reel_image", side_effect=generate_missing), \
             patch.object(app.reel_tools, "generate_voiceover", return_value=folder / "voice.wav"), \
             patch.object(app.reel_tools, "wav_duration", return_value=8.0), \
             patch.object(app.reel_tools, "create_motion_video", side_effect=make_source), \
             patch.object(app.media_storage, "store_file"), \
             patch.object(app, "_process_reel_files"):
            (folder / "voice.wav").write_bytes(b"voice")
            app._generate_reel_artifacts(self.user["user_id"], self.reel_id, topic)
        self.assertEqual(len(generated), 2)
        with app.connect() as connection:
            saved = connection.execute("SELECT scenes_json FROM reel_suggestions WHERE id=?", (self.reel_id,)).fetchone()
        final_scenes = json.loads(saved["scenes_json"])
        self.assertEqual(len(final_scenes), 3)
        self.assertEqual(final_scenes[0]["image_path"], preserved_path)
        self.assertTrue(all(Path(scene["image_path"]).is_file() for scene in final_scenes))

    def test_legacy_graphics_cannot_be_approved_or_published(self):
        with self.assertRaises(HTTPException) as error:
            app.approve_reel_suggestion(self.reel_id, self.user)
        self.assertEqual(error.exception.status_code, 409)
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET status='ready_for_review' WHERE id=?", (self.reel_id,))
        with self.assertRaises(HTTPException):
            app.approve_reel_suggestion(self.reel_id, self.user)
        with app.connect() as connection:
            connection.execute("UPDATE reel_suggestions SET provider='local_flux_ffmpeg_motion' WHERE id=?", (self.reel_id,))
        result = app.approve_reel_suggestion(self.reel_id, self.user)
        self.assertEqual(result["status"], "scheduled")
        with app.connect() as connection:
            row = connection.execute(
                "SELECT r.status,r.linked_post_id,p.status AS post_status,p.post_type,p.explicitly_scheduled "
                "FROM reel_suggestions r JOIN posts p ON p.id=r.linked_post_id WHERE r.id=?",
                (self.reel_id,),
            ).fetchone()
        self.assertEqual((row["status"], row["post_status"], row["post_type"]),
                         ("scheduled", "scheduled", "reel"))
        self.assertEqual(row["explicitly_scheduled"], 0)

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
            post = connection.execute("SELECT post_type,status,reel_id,explicitly_scheduled FROM posts WHERE id=?", (result["post_id"],)).fetchone()
        self.assertEqual((post["post_type"], post["status"], post["reel_id"]), ("reel", "scheduled", self.reel_id))
        self.assertEqual(post["explicitly_scheduled"], 1)

    def test_rejected_reel_cannot_be_scheduled(self):
        app.reject_reel_suggestion(self.reel_id, self.user)
        with self.assertRaises(HTTPException):
            app.schedule_reel_suggestion(self.reel_id, {"scheduled_at": (app.now()+timedelta(days=1)).isoformat()}, self.user)

    def test_publish_now_rechecks_reel_approval(self):
        with app.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO posts(topic,caption,hashtags,image_path,status,created_at,owner_user_id,post_type,reel_id)
                   VALUES(?,?,?,?,?,?,?,?,?) RETURNING id""",
                ("Python developer tools", "Caption", '["Python"]', str(self.video), "scheduled",
                 app.now().isoformat(), self.user["user_id"], "reel", self.reel_id),
            )
            post_id = cursor.fetchone()["id"]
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
        self.assertEqual(job["requirements"], {"duration_seconds": "match complete narration", "width": 1080, "height": 1920, "format": "mp4"})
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
