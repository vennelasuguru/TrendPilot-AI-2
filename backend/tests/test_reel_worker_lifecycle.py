import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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


class ReelWorkerLifecycleTests(unittest.TestCase):
    def setUp(self):
        app._reel_jobs.clear()

    def tearDown(self):
        app._reel_jobs.clear()

    def test_artifact_generation_rejects_three_scene_contract(self):
        with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app.reel_tools, "generate_reel_assets", return_value={"scenes": [{}, {}, {}]}):
            with self.assertRaisesRegex(RuntimeError, "exactly four"):
                app._generate_reel_artifacts("owner-1", 42, "Topic")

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


if __name__ == "__main__":
    unittest.main()
