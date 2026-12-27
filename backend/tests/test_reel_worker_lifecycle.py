import os
import sys
import tempfile
import unittest
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from PIL import Image

os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app


class FakeCursor:
    def __init__(self, *, rowcount=0, row=None, rows=None):
        self.rowcount = rowcount
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self.handler(sql, params)


@pytest.mark.no_postgres_fixture
class ReelWorkerLifecycleTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _set_tmp_path(self, tmp_path):
        self._tmp_path = tmp_path

    def setUp(self):
        app._reel_jobs.clear()

    def tearDown(self):
        app._reel_jobs.clear()

    def test_artifact_generation_rejects_fewer_than_three_scenes(self):
        with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app.reel_tools, "generate_reel_assets", return_value={"scenes": [{}, {}]}):
            with self.assertRaisesRegex(RuntimeError, "three or four"):
                app._generate_reel_artifacts("owner-1", 42, "Topic")

    def test_interrupted_job_reuses_valid_source_and_skips_image_generation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir)
            source = folder / "source.mp4"
            voice = folder / "voiceover.wav"
            source.write_bytes(b"local source")
            voice.write_bytes(b"local voice")
            existing = {"scenes_json": "[]", "video_path": str(source),
                        "voiceover_path": str(voice), "narration": "Stored narration"}
            connection = FakeConnection(lambda sql, params: FakeCursor(row=existing))
            with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                 patch.object(app, "connect", return_value=connection), \
                 patch.object(app, "_reel_folder", return_value=folder), \
                 patch.object(app.reel_tools, "validate_video"), \
                 patch.object(app, "_process_reel_files") as finish, \
                 patch.object(app.reel_tools, "generate_reel_assets") as generate:
                app._generate_reel_artifacts("owner-1", 42, "Topic")
            generate.assert_not_called()
            finish.assert_called_once_with("owner-1", 42, voice_path=voice, source_validated=True)

    def test_interrupted_final_video_is_adopted_without_second_render(self):
        outputs_dir = self._tmp_path / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        folder = outputs_dir
        source = folder / "source.mp4"
        final = folder / "final.mp4"
        voice = folder / "voiceover.wav"
        source.write_bytes(b"source")
        final.write_bytes(b"completed final")
        voice.write_bytes(b"voice")
        reel = {"id": 43, "video_path": str(source), "final_video_path": None,
                "narration": "Stored narration", "voiceover_path": str(voice)}
        connection = FakeConnection(lambda sql, params: FakeCursor(rowcount=1))
        with patch.object(app, "OUTPUTS", outputs_dir), \
             patch.object(app, "_reel_record", return_value=reel), \
             patch.object(app, "_reel_folder", return_value=folder), \
             patch.object(app, "connect", return_value=connection), \
             patch.object(app.reel_tools, "wav_duration", return_value=8.0), \
             patch.object(app.reel_tools, "write_subtitles", return_value=folder / "subtitles.srt"), \
             patch.object(app.reel_tools, "validate_video") as validate, \
             patch.object(app.reel_tools, "process_video") as render, \
             patch.object(app.reel_tools, "create_thumbnail", return_value=folder / "thumbnail.jpg"), \
             patch.object(app.media_storage, "sync_tree", return_value=(0, [])), \
             patch.object(
                 app.media_storage,
                 "read_file",
                 side_effect=lambda path, root: Path(path).read_bytes() if app.media_storage._key(path, root) else None,
             ):
            app._process_reel_files("owner-1", 43, voice_path=voice, source_validated=True)
        validate.assert_called_once_with(final, require_audio=True)
        render.assert_not_called()
        self.assertTrue(any("status='ready_for_review'" in sql for sql, _ in connection.calls))

    def test_failed_reel_reuses_saved_scenes_narration_and_voiceover(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir)
            scenes = []
            for index in range(3):
                image = folder / f"scene-{index}.jpg"
                Image.new("RGB", (32, 32), (index * 40, 20, 10)).save(image)
                scenes.append({"image_path": str(image), "image_prompt": f"Saved topic scene {index}",
                               "description": f"Saved scene {index}"})
            voice = folder / "voiceover.wav"
            voice.write_bytes(b"existing narration audio" * 20)
            source = folder / "source.mp4"
            source.write_bytes(b"broken source video")
            existing = {
                "scenes_json": json.dumps(scenes), "video_path": str(source),
                "voiceover_path": str(voice), "narration": "Original saved narration.",
                "video_prompt": "Original saved prompt", "caption": "Original saved caption",
                "hashtags": '["OriginalTag"]',
            }
            updates = []

            def handler(sql, params):
                if "SELECT scenes_json" in sql:
                    return FakeCursor(row=existing)
                if "SELECT reserved_images" in sql:
                    return FakeCursor(row={"reserved_images": 0})
                updates.append((sql, params))
                return FakeCursor(rowcount=1)

            connection = FakeConnection(handler)

            def create_motion(topic, render_scenes, output, duration):
                self.assertEqual(topic, "Original topic")
                self.assertEqual([scene["image_path"] for scene in render_scenes],
                                 [scene["image_path"] for scene in scenes])
                output = Path(output)
                output.write_bytes(b"rendered valid source")
                return output

            with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                 patch.object(app, "connect", return_value=connection), \
                 patch.object(app, "_reel_folder", return_value=folder), \
                 patch.object(app.reel_tools, "generate_reel_assets") as generate_assets, \
                 patch.object(app.reel_tools, "generate_voiceover") as generate_voice, \
                 patch.object(app.reel_tools, "create_motion_video", side_effect=create_motion) as render, \
                 patch.object(app.reel_tools, "validate_video", side_effect=ValueError("invalid source")), \
                 patch.object(app.reel_tools, "wav_duration", return_value=8.0), \
                 patch.object(app.media_storage, "store_file"), \
                 patch.object(app, "_process_reel_files") as finish:
                app._generate_reel_artifacts("owner-1", 52, "Original topic")

            generate_assets.assert_not_called()
            generate_voice.assert_not_called()
            render.assert_called_once()
            finish.assert_called_once_with("owner-1", 52, voice_path=voice, source_validated=True)
            asset_updates = [params for sql, params in updates if "SET video_prompt=?,narration=?" in sql]
            self.assertTrue(asset_updates)
            self.assertEqual(asset_updates[0][1], "Original saved narration.")
            self.assertEqual(asset_updates[0][2], "Original saved caption")

    def test_retry_reuses_three_valid_topic_images_and_generates_only_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            folder = root / "reel"
            preserved = root / "scene-1.png"
            Image.new("RGB", (512, 640), "navy").save(preserved)
            existing = {"scenes_json": json.dumps([{"image_path": str(preserved)}]),
                        "video_path": None, "voiceover_path": None, "narration": ""}

            def handler(sql, params):
                if "SELECT scenes_json" in sql:
                    return FakeCursor(row=existing)
                if "SELECT reserved_images" in sql:
                    return FakeCursor(row={"reserved_images": 0})
                return FakeCursor(row=None, rowcount=1)

            connection = FakeConnection(handler)
            assets = {"narration": "A specific factual explanation of the topic. " * 24,
                      "caption": "Story", "hashtags": ["Topic"], "video_prompt": "Story",
                      "scenes": [{"description": f"Scene {index}", "image_prompt": f"Visual {index}"}
                                 for index in range(3)]}
            generated = []

            def create_image(prompt, topic):
                path = root / f"generated-{len(generated)}.png"
                Image.new("RGB", (512, 640), (30 + len(generated), 50, 70)).save(path)
                generated.append(path)
                return str(path)

            def create_source(topic, scenes, path, duration):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"source")
                return path

            with patch.object(app, "connect", return_value=connection), \
                 patch.object(app, "_reel_folder", return_value=folder), \
                 patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
                 patch.object(app.reel_tools, "generate_reel_assets", return_value=assets), \
                 patch.object(app, "create_reel_image", side_effect=create_image), \
                 patch.object(app.reel_tools, "generate_voiceover", return_value=folder / "voice.wav"), \
                 patch.object(app.reel_tools, "wav_duration", return_value=8.0), \
                 patch.object(app.reel_tools, "create_motion_video", side_effect=create_source), \
                 patch.object(app.media_storage, "store_file"), \
                 patch.object(app.media_storage, "ensure_local", return_value=False), \
                 patch.object(app, "_process_reel_files"):
                (folder / "voice.wav").parent.mkdir(parents=True, exist_ok=True)
                (folder / "voice.wav").write_bytes(b"voice")
                app._generate_reel_artifacts("owner-1", 42, "Topic")

            self.assertEqual(len(generated), 2)
            saved = next(params[0] for sql, params in connection.calls if "SET scenes_json=?,updated_at=?" in sql)
            scenes = json.loads(saved)
            self.assertEqual(len(scenes), 3)
            self.assertEqual(scenes[0]["image_path"], str(preserved))
            self.assertTrue(all(Path(scene["image_path"]).is_file() for scene in scenes))

    def test_recovery_marks_stopped_worker_retryable_and_releases_reservation(self):
        stale = {"id": 49, "owner_user_id": "owner-1", "updated_at": "2020-01-01T00:00:00+00:00",
                 "reservation_owner": "shared-cloudflare-account", "reservation_date": "2020-01-01",
                 "reserved_images": 4, "generated_images": 2}
        connection = FakeConnection(lambda sql, params: FakeCursor(rows=[stale])
                                    if "SELECT id,owner_user_id,updated_at,reservation_owner" in sql
                                    else FakeCursor(rowcount=1))
        with patch.object(app, "connect", return_value=connection), patch.object(app, "log"):
            self.assertEqual(app.recover_interrupted_reel_jobs(), 1)
        recovery_update = next(call for call in connection.calls
                               if "status='failed',error=?,next_retry_at=?" in call[0])
        self.assertIn("worker stopped", recovery_update[1][0].lower())
        self.assertIsNotNone(recovery_update[1][1])
        self.assertIn("reserved_images=0", recovery_update[0])

    def test_recovery_retries_only_postgres_deadlocks(self):
        class DeadlockError(RuntimeError):
            sqlstate = "40P01"

        connections = []
        deadlock_pending = [True]

        def handler(sql, params):
            if "WHERE status='failed' AND next_retry_at IS NULL" in sql and deadlock_pending[0]:
                deadlock_pending[0] = False
                raise DeadlockError("deadlock detected")
            return FakeCursor(rowcount=1)

        def connect():
            connection = FakeConnection(handler)
            connections.append(connection)
            return connection

        with patch.object(app, "connect", side_effect=connect), \
             patch.object(app.time, "sleep") as sleep:
            self.assertEqual(app.recover_interrupted_reel_jobs(), 0)

        self.assertEqual(len(connections), 2)
        sleep.assert_called_once_with(0.1)

    def test_recovery_does_not_retry_other_database_errors(self):
        class DatabaseError(RuntimeError):
            sqlstate = "XX000"

        connection = FakeConnection(
            lambda sql, params: (_ for _ in ()).throw(DatabaseError("database error"))
            if "WHERE status='failed' AND next_retry_at IS NULL" in sql
            else FakeCursor(rowcount=1)
        )
        with patch.object(app, "connect", return_value=connection), \
             patch.object(app.time, "sleep") as sleep:
            with self.assertRaisesRegex(DatabaseError, "database error"):
                app.recover_interrupted_reel_jobs()
        sleep.assert_not_called()

    def test_automatic_queue_starts_worker_for_authenticated_account(self):
        def handler(sql, params):
            if "WHERE status='failed'" in sql:
                return FakeCursor(rows=[])
            if "SELECT * FROM trends" in sql:
                return FakeCursor(rows=[{"id": 7, "topic": "Local Reel test", "summary": "Supported facts."}])
            if "SELECT topic_key,topic FROM reel_suggestions" in sql:
                return FakeCursor(rows=[])
            self.fail(f"Unexpected queue query: {sql}")

        with patch.object(app, "_reel_auto_enabled", return_value=True), \
             patch.object(app, "recover_interrupted_reel_jobs", return_value=0), \
             patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app, "connect", side_effect=lambda: FakeConnection(handler)), \
             patch.object(app, "discover_and_store"), \
             patch.object(app, "authenticated_account_user_ids", return_value=["owner-1"]), \
             patch.object(app, "filter_software_it_topics", side_effect=lambda rows: rows), \
             patch.object(app, "diversify_topics", side_effect=lambda rows, limit: rows), \
             patch.object(app, "_reels_created_today", return_value=0), \
             patch.object(app, "_create_reel_prompt", return_value=42) as create, \
             patch.object(app, "_start_reel_worker", return_value=True) as start:
            app.generate_daily_reel_suggestions()
        create.assert_called_once()
        start.assert_called_once_with("owner-1", {"id": 7, "topic": "Local Reel test", "summary": "Supported facts."}, 42)

    def test_worker_runs_without_manual_request_and_releases_job(self):
        def handler(sql, params):
            if "generation_attempts=generation_attempts+1" in sql:
                return FakeCursor(rowcount=1)
            if "SELECT status FROM reel_suggestions" in sql:
                return FakeCursor(row={"status": "ready_for_review"})
            return FakeCursor(rowcount=1)

        class InlineThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        with patch.object(app, "connect", side_effect=lambda: FakeConnection(handler)), \
             patch.object(app, "_generate_reel_artifacts") as generate, \
             patch.object(app, "_reel_auto_enabled", return_value=False), \
             patch.object(app.threading, "Thread", InlineThread):
            self.assertTrue(app._start_reel_worker("owner-1", {"topic": "Topic"}, 42))
        generate.assert_called_once()
        self.assertFalse(app._reel_jobs)

    def test_worker_is_queued_in_background_and_marks_processing_before_render(self):
        connection = FakeConnection(lambda sql, params: FakeCursor(rowcount=1))
        spawned = []

        class DeferredThread:
            def __init__(self, target, **kwargs):
                self.target = target
                self.started = False

            def start(self):
                self.started = True
                spawned.append(self)

        with patch.object(app, "connect", return_value=connection), \
             patch.object(app.threading, "Thread", DeferredThread), \
             patch.object(app, "_generate_reel_artifacts") as generate:
            self.assertTrue(app._start_reel_worker("owner-1", {"topic": "Topic", "summary": "Facts."}, 50))
        self.assertEqual(len(spawned), 1)
        self.assertTrue(spawned[0].started)
        self.assertTrue(any("SET status='processing'" in call[0] for call in connection.calls))
        generate.assert_not_called()

    def test_failed_worker_records_bounded_retry(self):
        connections = []

        def handler(sql, params):
            if "generation_attempts=generation_attempts+1" in sql:
                return FakeCursor(rowcount=1)
            if "SELECT generation_attempts" in sql:
                return FakeCursor(row={"generation_attempts": 1})
            return FakeCursor(rowcount=1)

        def connect():
            connection = FakeConnection(handler)
            connections.append(connection)
            return connection

        class InlineThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        with patch.object(app, "connect", side_effect=connect), \
             patch.object(app, "_generate_reel_artifacts", side_effect=RuntimeError("temporary FFmpeg failure")), \
             patch.object(app, "_reel_auto_enabled", return_value=False), \
             patch.object(app, "log"), \
             patch.object(app.threading, "Thread", InlineThread):
            self.assertTrue(app._start_reel_worker("owner-1", {"topic": "Topic"}, 43))
        failure_update = [call for conn in connections for call in conn.calls
                          if "status='failed',error=?,next_retry_at=?" in call[0]]
        self.assertEqual(len(failure_update), 1)
        self.assertIsNotNone(failure_update[0][1][1])
        self.assertFalse(app._reel_jobs)

    def test_quota_failure_is_deferred_for_a_day_without_burning_attempts(self):
        class QuotaError(RuntimeError):
            quota_exhausted = True
            provider_code = 9999

        connections = []

        def handler(sql, params):
            if "generation_attempts=generation_attempts+1" in sql:
                return FakeCursor(rowcount=1)
            if "SELECT generation_attempts" in sql:
                return FakeCursor(row={"generation_attempts": 1})
            return FakeCursor(rowcount=1)

        class InlineThread:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        with patch.object(app, "connect", side_effect=lambda: self._record_connection(connections, handler)), \
             patch.object(app, "_generate_reel_artifacts", side_effect=QuotaError("quota exhausted")), \
             patch.object(app, "_reel_auto_enabled", return_value=False), \
             patch.object(app, "log"), \
             patch.object(app.threading, "Thread", InlineThread):
            self.assertTrue(app._start_reel_worker("owner-1", {"topic": "Topic"}, 48))
        quota_updates = [call for connection in connections for call in connection.calls
                         if "generation_attempts=0" in call[0] and "next_retry_at" in call[0]]
        self.assertEqual(len(quota_updates), 1)
        retry_at = datetime.fromisoformat(quota_updates[0][1][1])
        self.assertGreaterEqual(retry_at, app.now() + timedelta(hours=23, minutes=59))
        self.assertFalse(app._reel_jobs)

    @staticmethod
    def _record_connection(connections, handler):
        connection = FakeConnection(handler)
        connections.append(connection)
        return connection

    def test_database_claim_failure_releases_worker_lock(self):
        connection_calls = 0

        def connect():
            nonlocal connection_calls
            connection_calls += 1
            if connection_calls == 1:
                return FakeConnection(lambda sql, params: FakeCursor(row=None))
            raise RuntimeError("local database unavailable")

        with patch.object(app, "connect", side_effect=connect), \
             patch.object(app.logger, "exception"):
            self.assertFalse(app._start_reel_worker("owner-1", {"topic": "Topic"}, 46))
        self.assertFalse(app._reel_jobs)

    def test_thread_start_failure_is_queued_for_retry(self):
        connections = []

        def handler(sql, params):
            return FakeCursor(rowcount=1)

        def connect():
            connection = FakeConnection(handler)
            connections.append(connection)
            return connection

        class BrokenThread:
            def __init__(self, target, **kwargs):
                pass

            def start(self):
                raise RuntimeError("thread unavailable")

        with patch.object(app, "connect", side_effect=connect), \
             patch.object(app.threading, "Thread", BrokenThread), \
             patch.object(app.logger, "exception"):
            self.assertFalse(app._start_reel_worker("owner-1", {"topic": "Topic"}, 47))
        retry_updates = [call for conn in connections for call in conn.calls
                         if "status='failed',error=?,next_retry_at=?" in call[0]]
        self.assertEqual(len(retry_updates), 1)
        self.assertIsNotNone(retry_updates[0][1][1])
        self.assertFalse(app._reel_jobs)

    def test_pending_reel_cannot_publish_before_approval(self):
        user = {"id": "owner-1"}
        reel = {"id": 44, "status": "ready_for_review", "linked_post_id": None}
        with patch.object(app, "owner_id", return_value="owner-1"), \
             patch.object(app, "_reel_record", return_value=reel), \
             patch.object(app, "publish_now_immediately") as publish:
            with self.assertRaises(app.HTTPException) as raised:
                app.publish_reel_now(44, user)
        self.assertEqual(raised.exception.status_code, 409)
        publish.assert_not_called()

    def test_ready_reel_is_exposed_as_pending_approval(self):
        row = {"id": 45, "status": "ready_for_review"}

        def handler(sql, params):
            return FakeCursor(rows=[row])

        with patch.object(app, "owner_id", return_value="owner-1"), \
             patch.object(app, "connect", side_effect=lambda: FakeConnection(handler)), \
             patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app, "_reels_created_today", return_value=1), \
             patch.object(app, "_reel_view", side_effect=lambda item, owner: item):
            result = app.list_reel_suggestions({"id": "owner-1"})
        self.assertEqual(result["reels"][0]["status"], "ready_for_review")
        frontend = (Path(__file__).resolve().parents[2] / "frontend" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('ready_for_review:"Pending Approval"', frontend)

    def test_recover_and_retry_starts_single_due_failed_reel(self):
        due_row = {
            "id": 62,
            "owner_user_id": "owner-1",
            "topic": "Saved topic",
            "source_url": "",
            "source_context": "Saved facts.",
        }
        connection = FakeConnection(lambda sql, params: FakeCursor(rows=[due_row]))
        with patch.object(app, "recover_interrupted_reel_jobs", return_value=1), \
             patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app, "connect", return_value=connection), \
             patch.object(app, "log"), \
             patch.object(app, "_start_reel_worker", return_value=True) as start_worker:
            recovered = app._recover_and_retry_reel_jobs()
        self.assertEqual(recovered, 1)
        start_worker.assert_called_once_with(
            "owner-1",
            {"topic": "Saved topic", "url": "", "summary": "Saved facts."},
            62,
        )

    def test_recovery_uses_postgres_advisory_lock_and_skips_when_held(self):
        connection = FakeConnection(lambda sql, params: FakeCursor(row={"locked": False}))
        with patch.object(app, "USE_POSTGRES", True), \
             patch.object(app, "connect", return_value=connection):
            self.assertEqual(app._recover_interrupted_reel_jobs_once(), [])
        self.assertTrue(any("pg_try_advisory_xact_lock" in sql for sql, _ in connection.calls))

    def test_reels_created_today_excludes_failed_and_stale_processing_rows(self):
        captured = {}

        def handler(sql, params):
            captured["sql"] = sql
            captured["params"] = params
            return FakeCursor(row={"n": 1})

        with patch.object(app, "connect", return_value=FakeConnection(handler)):
            self.assertEqual(app._reels_created_today("owner-1"), 1)
        self.assertIn("ready_for_review", captured["sql"])
        self.assertIn("published", captured["sql"])
        self.assertIn("updated_at>=?", captured["sql"])
        self.assertNotIn("'failed'", captured["sql"])

    def test_process_reel_files_verifies_thumbnail_in_storage_before_ready(self):
        outputs_dir = self._tmp_path / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        source = outputs_dir / "source.mp4"
        final = outputs_dir / "final.mp4"
        voice = outputs_dir / "voiceover.wav"
        thumb = outputs_dir / "thumbnail.jpg"
        source.write_bytes(b"source")
        final.write_bytes(b"final mp4 bytes")
        voice.write_bytes(b"voice")
        thumb.write_bytes(b"x" * 256)
        reel = {"id": 62, "video_path": str(source), "final_video_path": str(final),
                "narration": "Stored narration", "voiceover_path": str(voice)}
        connection = FakeConnection(lambda sql, params: FakeCursor(rowcount=1))

        def fake_read(path, root):
            return Path(path).read_bytes() if Path(path).name == "final.mp4" else None

        with patch.object(app, "OUTPUTS", outputs_dir), \
             patch.object(app, "_reel_record", return_value=reel), \
             patch.object(app, "_reel_folder", return_value=outputs_dir), \
             patch.object(app, "connect", return_value=connection), \
             patch.object(app.reel_tools, "wav_duration", return_value=8.0), \
             patch.object(app.reel_tools, "write_subtitles", return_value=outputs_dir / "subtitles.srt"), \
             patch.object(app.reel_tools, "validate_video"), \
             patch.object(app.reel_tools, "create_thumbnail", return_value=thumb), \
             patch.object(app.media_storage, "sync_tree", return_value=(2, [])), \
             patch.object(app.media_storage, "enabled", return_value=True), \
             patch.object(app.media_storage, "read_file", side_effect=fake_read), \
             patch.object(app, "log"):
            with self.assertRaisesRegex(RuntimeError, "thumbnail"):
                app._process_reel_files("owner-1", 62, voice_path=voice, source_validated=True)
        self.assertFalse(any("status='ready_for_review'" in sql for sql, _ in connection.calls))
        self.assertTrue(any("next_retry_at=?" in sql for sql, _ in connection.calls))

    def test_startup_registers_reel_worker_recovery_job(self):
        added_jobs = {}

        class FakeScheduler:
            running = False

            def add_job(self, func, trigger, **kwargs):
                added_jobs[kwargs["id"]] = (func, trigger, kwargs)

            def start(self):
                self.running = True

        fake_scheduler = FakeScheduler()
        spawned_names = []

        class FakeThread:
            def __init__(self, target, name=None, daemon=None):
                spawned_names.append(name)

            def start(self):
                pass

        with patch.object(app, "init_db"), \
             patch.object(app, "cleanup_expired_media", return_value={"blobs_deleted": 0, "files_deleted": 0}), \
             patch.object(app, "SCHEDULER_ENABLED", True), \
             patch.object(app, "scheduler", fake_scheduler), \
             patch.object(app, "log"), \
             patch.object(app.threading, "Thread", FakeThread):
            app.startup()
        self.assertIn("reel_worker_recovery", added_jobs)
        self.assertEqual(added_jobs["reel_worker_recovery"][2]["minutes"], 5)
        self.assertEqual(added_jobs["reel_worker_recovery"][2]["max_instances"], 1)
        self.assertIn("startup_reel_recovery", spawned_names)


if __name__ == "__main__":
    unittest.main()
