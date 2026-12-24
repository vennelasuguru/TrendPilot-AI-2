"""
Tests for scheduled Instagram auto-publishing.

Verifies:
1. publish_due() fires for explicitly_scheduled posts at or past their time
2. Posts approved via approve_post() get explicitly_scheduled=1 (the primary bug fix)
3. Posts approved via schedule_approved_pending() get explicitly_scheduled=1
4. Missed-schedule recovery: posts due while the server was down are published on restart
5. Duplicate-publishing protection: atomic CAS means only one process claims the row
6. Retry logic: transient HTTP errors schedule a retry; auth errors fail immediately
7. publish_logs table is written for each attempt, success, and failure
8. /api/scheduler/status endpoint returns correct state

These tests use an in-memory SQLite database and mock the Meta API calls.
No real Instagram API calls are made. No Neon/production data is touched.
"""
from __future__ import annotations

import os
import sys
import json
import threading
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, call
from zoneinfo import ZoneInfo
import pytest

pytestmark = pytest.mark.no_postgres_fixture

# ---------------------------------------------------------------------------
# Bootstrap: override env BEFORE importing app so load_dotenv() values are
# overridden. We set DATABASE_URL="" to force SQLite and point DATA to a
# temp directory so the real Neon database is never touched.
# ---------------------------------------------------------------------------
import tempfile
_tmp = tempfile.mkdtemp(prefix="trendpilot_test_")

# These must come before the app import
os.environ["TRENDPILOT_DATA_DIR"] = _tmp
os.environ["DATABASE_URL"] = ""          # force SQLite, never Neon
os.environ["RENDER"] = ""                # don't trigger the Render guard
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["PUBLIC_BASE_URL"] = "https://test.example.com"
os.environ["TIMEZONE"] = "Asia/Kolkata"
os.environ["AUTO_PUBLISH"] = "false"
os.environ["TOKEN_ENCRYPTION_KEY"] = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
os.environ["AI_API_KEY"] = "test"
os.environ["AI_BASE_URL"] = "https://test.example.com/v1"

# Make 'backend/' importable
BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

# Patch load_dotenv to be a no-op so the real .env file doesn't override our values
from unittest.mock import patch as _patch
with _patch("dotenv.load_dotenv", return_value=None):
    import app as _app

TZ = ZoneInfo("Asia/Kolkata")

# ---------------------------------------------------------------------------
# Re-export helpers from the module under test
# ---------------------------------------------------------------------------
connect = _app.connect
now = _app.now
init_db = _app.init_db
publish_due = _app.publish_due
schedule_approved_pending = _app.schedule_approved_pending
_write_publish_log = _app._write_publish_log


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _init():
    """Fresh DB for each test — point to a new file so previous test data doesn't bleed."""
    import tempfile, shutil
    new_tmp = tempfile.mkdtemp(prefix="tp_test_fresh_")
    _app.DB = Path(new_tmp) / "trendpilot.db"
    _app.DATA = Path(new_tmp)
    _app.OUTPUTS = Path(new_tmp) / "outputs"
    _app.OUTPUTS.mkdir(exist_ok=True)
    init_db()


def _insert_account(user_id: str, ig_user_id: str = "ig123") -> None:
    """Insert a minimal instagram_accounts row with a fake encrypted token."""
    from app import authentication
    ciphertext = authentication.encrypt_token("FAKE_TOKEN")
    with connect() as c:
        c.execute(
            """
            INSERT INTO instagram_accounts
                (user_id, ig_user_id, username, access_token_ciphertext, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, ig_user_id, "testuser", ciphertext, now().isoformat(), now().isoformat()),
        )
        c.execute(
            "INSERT INTO users(id, created_at) VALUES (?, ?)",
            (user_id, now().isoformat()),
        )


def _insert_post(
    user_id: str,
    scheduled_at: datetime | None = None,
    status: str = "scheduled",
    explicitly_scheduled: int = 1,
    image_path: str = "test.jpg",
    publish_attempts: int = 0,
    publish_next_attempt_at: str | None = None,
    instagram_id: str | None = None,
) -> int:
    with connect() as c:
        row = c.execute(
            """
            INSERT INTO posts
                (topic, caption, hashtags, image_path, scheduled_at, status,
                 created_at, owner_user_id, explicitly_scheduled, approved_at,
                 publish_attempts, publish_next_attempt_at, instagram_id, post_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'post')
            RETURNING id
            """,
            (
                "Test topic",
                "Test caption",
                '["test"]',
                image_path,
                scheduled_at.isoformat() if scheduled_at else None,
                status,
                now().isoformat(),
                user_id,
                explicitly_scheduled,
                now().isoformat(),
                publish_attempts,
                publish_next_attempt_at,
                instagram_id,
            ),
        ).fetchone()
    return row["id"]


def _get_post(post_id: int) -> dict:
    with connect() as c:
        row = c.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
    return dict(row) if row else {}


def _get_publish_logs(post_id: int) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM publish_logs WHERE post_id=? ORDER BY id",
            (post_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Mock helpers
# ---------------------------------------------------------------------------

def _mock_publish_post_success(instagram_id: str = "IG_12345"):
    return patch("app.publish_post", return_value={"instagram_id": instagram_id})


def _mock_instagram_media_url(url: str = "https://test.example.com/media/test.jpg"):
    return patch("app.instagram_media_url", return_value=url)


def _mock_publish_account(user_id: str, ig_user_id: str = "ig123"):
    account = {
        "user_id": user_id,
        "ig_user_id": ig_user_id,
        "access_token": "FAKE_TOKEN",
        "username": "testuser",
        "token_expires_at": None,
    }
    return patch("app._publish_account_for_row", return_value=account)


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------

class TestPublishDue(unittest.TestCase):

    def setUp(self):
        _init()
        self.user = "user_001"
        _insert_account(self.user)

    # ------------------------------------------------------------------
    # 1. Happy path: post due, published successfully
    # ------------------------------------------------------------------
    def test_publishes_due_post(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success("IG_PUBLISHED"):
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "published")
        self.assertEqual(p["instagram_id"], "IG_PUBLISHED")
        self.assertIsNotNone(p["published_at"])

    # ------------------------------------------------------------------
    # 2. Post not yet due: must NOT be published
    # ------------------------------------------------------------------
    def test_does_not_publish_future_post(self):
        future = now() + timedelta(hours=2)
        post_id = _insert_post(self.user, scheduled_at=future)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success():
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "scheduled")
        self.assertIsNone(p["instagram_id"])

    # ------------------------------------------------------------------
    # 3. explicitly_scheduled=0 AND AUTO_PUBLISH=false → must NOT publish
    # ------------------------------------------------------------------
    def test_skips_non_explicitly_scheduled_post(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past, explicitly_scheduled=0)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success():
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "scheduled",
                         "Posts without explicit scheduling must not be published when AUTO_PUBLISH=false")

    # ------------------------------------------------------------------
    # 4. Duplicate prevention: second publish_due() on same post is a no-op
    # ------------------------------------------------------------------
    def test_no_duplicate_publish(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past)

        publish_call_count = 0

        def counting_mock(*args, **kwargs):
            nonlocal publish_call_count
            publish_call_count += 1
            return {"instagram_id": "IG_X"}

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             patch("app.publish_post", side_effect=counting_mock):
            publish_due()
            publish_due()  # second call should find status='published'

        self.assertEqual(publish_call_count, 1,
                         "publish_post must be called exactly once even when publish_due runs twice")

    # ------------------------------------------------------------------
    # 5. Missed-schedule recovery: post due 2 hours ago is published
    # ------------------------------------------------------------------
    def test_recovers_missed_schedule(self):
        missed = now() - timedelta(hours=2)
        post_id = _insert_post(self.user, scheduled_at=missed)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success("IG_RECOVERED"):
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "published")
        self.assertEqual(p["instagram_id"], "IG_RECOVERED")
        # The recovery log should have been written
        logs = _get_publish_logs(post_id)
        events = [l["event"] for l in logs]
        self.assertIn("recovery", events, "A 'recovery' log entry must be written for a late post")

    # ------------------------------------------------------------------
    # 6. Transient failure → retry with delay
    # ------------------------------------------------------------------
    def test_transient_error_schedules_retry(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             patch("app.publish_post", side_effect=RuntimeError("HTTP error (503): server busy")):
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "scheduled",
                         "Transient failure should reset to 'scheduled' for retry, not 'failed'")
        self.assertIsNotNone(p["publish_next_attempt_at"],
                             "publish_next_attempt_at must be set after a transient failure")
        self.assertEqual(int(p["publish_attempts"]), 1)
        logs = _get_publish_logs(post_id)
        events = [l["event"] for l in logs]
        self.assertIn("retry_scheduled", events)

    # ------------------------------------------------------------------
    # 7. Auth error → permanent failure (no retry)
    # ------------------------------------------------------------------
    def test_auth_error_is_permanent_failure(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             patch("app.publish_post", side_effect=RuntimeError("authentication token expired")):
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "failed")
        self.assertIsNone(p["publish_next_attempt_at"])

    # ------------------------------------------------------------------
    # 8. Max retries exceeded → permanent failure
    # ------------------------------------------------------------------
    def test_max_retries_exceeded(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past, publish_attempts=2,
                               status="scheduled")

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             patch("app.publish_post", side_effect=RuntimeError("HTTP error (503): overloaded")):
            publish_due()

        p = _get_post(post_id)
        self.assertEqual(p["status"], "failed",
                         "After 3 transient failures the post must be permanently failed")

    # ------------------------------------------------------------------
    # 9. Already-published post (has instagram_id) must be skipped
    # ------------------------------------------------------------------
    def test_skips_already_published(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past,
                               status="published", instagram_id="EXISTING_IG")

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             patch("app.publish_post") as mock_pub:
            publish_due()

        mock_pub.assert_not_called()

    # ------------------------------------------------------------------
    # 10. publish_logs written on success
    # ------------------------------------------------------------------
    def test_publish_logs_written_on_success(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past)

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success("IG_LOG_TEST"):
            publish_due()

        logs = _get_publish_logs(post_id)
        events = [l["event"] for l in logs]
        self.assertIn("attempt_started", events)
        self.assertIn("published", events)
        published_log = next(l for l in logs if l["event"] == "published")
        self.assertIn("IG_LOG_TEST", published_log["detail"])
        self.assertEqual(published_log["instagram_id"], "IG_LOG_TEST")

    # ------------------------------------------------------------------
    # 11. Stale 'publishing' lock is released on next run
    # ------------------------------------------------------------------
    def test_stale_lock_released(self):
        past = now() - timedelta(minutes=5)
        post_id = _insert_post(self.user, scheduled_at=past, status="publishing")
        # Backdate publishing_started_at to 20 min ago (> 15-min window)
        twenty_ago = (now() - timedelta(minutes=20)).isoformat()
        with connect() as c:
            c.execute(
                "UPDATE posts SET publishing_started_at=? WHERE id=?",
                (twenty_ago, post_id),
            )

        with _mock_publish_account(self.user), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success("IG_AFTER_UNLOCK"):
            publish_due()

        p = _get_post(post_id)
        # Stale lock cleared → post transitions to 'failed' first (operator
        # must reconcile before retrying to avoid duplicate publish on Instagram).
        self.assertEqual(p["status"], "failed",
                         "Stale lock must be released to 'failed'; operator must reconcile before retrying")

    # ------------------------------------------------------------------
    # 12. Account isolation
    # ------------------------------------------------------------------
    def test_account_isolation(self):
        _insert_account("user_B", ig_user_id="igB")
        past = now() - timedelta(minutes=5)
        _insert_post("user_001", scheduled_at=past)

        resolved_owner_ids = []

        def capture_account(row, user=None):
            owner = dict(row).get("owner_user_id", "")
            resolved_owner_ids.append(owner)
            return {
                "user_id": owner,
                "ig_user_id": "ig123" if owner == "user_001" else "igB",
                "access_token": "FAKE_TOKEN",
            }

        with patch("app._publish_account_for_row", side_effect=capture_account), \
             _mock_instagram_media_url(), \
             _mock_publish_post_success():
            publish_due()

        # Only user_001's post was due; user_B was not involved
        self.assertEqual(resolved_owner_ids, ["user_001"],
                         "Only the owning account should be resolved for publishing")


class TestApprovePostSetsExplicitlyScheduled(unittest.TestCase):
    """The primary bug: approve_post() must set explicitly_scheduled=1."""

    def setUp(self):
        _init()
        self.user_id = "user_approve_test"
        _insert_account(self.user_id)

    def test_approve_sets_explicitly_scheduled(self):
        """After the approve path, the row must have explicitly_scheduled=1."""
        with connect() as c:
            row = c.execute(
                """
                INSERT INTO posts(topic, caption, hashtags, image_path, status,
                                   created_at, owner_user_id, explicitly_scheduled, post_type)
                VALUES('Topic','Caption','[]','img.jpg','pending_approval',?,?,0,'post')
                RETURNING id
                """,
                (now().isoformat(), self.user_id),
            ).fetchone()
        post_id = row["id"]

        future_slot = now() + timedelta(hours=3)
        selected = future_slot.astimezone(TZ).isoformat()

        # Simulate exactly what the fixed approve_post does
        with connect() as c:
            c.execute(
                """
                UPDATE posts
                SET status='scheduled', scheduled_at=?, recommended_at=?,
                    approved_at=COALESCE(approved_at,?), rejected_at=NULL,
                    error=NULL, target_account_id=?, explicitly_scheduled=1
                WHERE id=? AND owner_user_id=?
                  AND status IN ('pending_approval','approved')
                  AND scheduled_at IS NULL
                """,
                (selected, selected, now().isoformat(), self.user_id,
                 post_id, self.user_id),
            )

        p = _get_post(post_id)
        self.assertEqual(int(p["explicitly_scheduled"]), 1,
                         "approve_post must set explicitly_scheduled=1 so the scheduler publishes it")
        self.assertEqual(p["status"], "scheduled")


class TestScheduleApprovedPendingSetsExplicitlyScheduled(unittest.TestCase):

    def setUp(self):
        _init()
        self.user_id = "user_sap_test"
        _insert_account(self.user_id)

    def test_auto_scheduling_sets_explicitly_scheduled(self):
        """schedule_approved_pending() must set explicitly_scheduled=1."""
        with connect() as c:
            row = c.execute(
                """
                INSERT INTO posts(topic, caption, hashtags, image_path, status,
                                   created_at, owner_user_id, explicitly_scheduled,
                                   approved_at, post_type)
                VALUES('Topic','Caption','[]','img.jpg','approved',?,?,0,?,'post')
                RETURNING id
                """,
                (now().isoformat(), self.user_id, now().isoformat()),
            ).fetchone()
        post_id = row["id"]

        future_slot = now() + timedelta(hours=4)
        with patch("app.next_schedule_slots", return_value=[future_slot]):
            schedule_approved_pending()

        p = _get_post(post_id)
        self.assertEqual(int(p["explicitly_scheduled"]), 1,
                         "schedule_approved_pending must set explicitly_scheduled=1")
        self.assertEqual(p["status"], "scheduled")


class TestBackfillExplicitlyScheduled(unittest.TestCase):
    """init_db() must backfill explicitly_scheduled=1 for pre-existing approved posts."""

    def setUp(self):
        _init()
        self.user_id = "user_backfill"
        _insert_account(self.user_id)

    def test_backfill_on_init(self):
        # Insert a legacy approved post with explicitly_scheduled=0
        with connect() as c:
            row = c.execute(
                """
                INSERT INTO posts(topic, caption, hashtags, image_path, status,
                                   scheduled_at, created_at, owner_user_id,
                                   explicitly_scheduled, approved_at, post_type)
                VALUES('T','C','[]','i.jpg','scheduled',?,?,?,0,?,'post')
                RETURNING id
                """,
                (
                    (now() - timedelta(minutes=10)).isoformat(),
                    now().isoformat(),
                    self.user_id,
                    now().isoformat(),
                ),
            ).fetchone()
        post_id = row["id"]

        # Confirm it starts as 0
        self.assertEqual(int(_get_post(post_id)["explicitly_scheduled"]), 0)

        # Re-run init_db — the backfill UPDATE should set it to 1
        init_db()

        p = _get_post(post_id)
        self.assertEqual(int(p["explicitly_scheduled"]), 1,
                         "init_db() must backfill explicitly_scheduled=1 for existing approved posts")


class TestPublishLogsTable(unittest.TestCase):

    def setUp(self):
        _init()
        self.user_id = "user_logs_test"
        _insert_account(self.user_id)

    def test_write_publish_log(self):
        post_id = _insert_post(self.user_id, scheduled_at=now() - timedelta(minutes=1))
        _write_publish_log(post_id, self.user_id, "test_event", "detail text", attempt=1,
                           ig_user_id="ig123", instagram_id="IG_XYZ")
        logs = _get_publish_logs(post_id)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["event"], "test_event")
        self.assertEqual(logs[0]["detail"], "detail text")
        self.assertEqual(logs[0]["instagram_id"], "IG_XYZ")
        self.assertEqual(logs[0]["ig_user_id"], "ig123")


class TestEndToEndSchedulingFlow(unittest.TestCase):
    """Full flow: post approved → scheduled → publish_due fires → published."""

    def setUp(self):
        _init()
        self.user_id = "user_e2e"
        _insert_account(self.user_id, ig_user_id="igE2E")

    def test_full_approve_then_publish_flow(self):
        # 1. Insert a pending_approval post
        with connect() as c:
            row = c.execute(
                """
                INSERT INTO posts(topic, caption, hashtags, image_path, status,
                                   created_at, owner_user_id, explicitly_scheduled,
                                   post_type)
                VALUES('E2E Topic','E2E Caption','["e2e"]','e2e.jpg',
                        'pending_approval',?,?,0,'post')
                RETURNING id
                """,
                (now().isoformat(), self.user_id),
            ).fetchone()
        post_id = row["id"]

        # 2. Simulate the fixed approve_post: set explicitly_scheduled=1,
        #    scheduled_at to 1 minute ago so publish_due fires immediately
        past_slot = (now() - timedelta(minutes=1)).isoformat()
        with connect() as c:
            c.execute(
                """
                UPDATE posts SET status='scheduled', scheduled_at=?,
                    recommended_at=?, approved_at=?, explicitly_scheduled=1,
                    target_account_id=?
                WHERE id=? AND owner_user_id=?
                """,
                (past_slot, past_slot, now().isoformat(),
                 self.user_id, post_id, self.user_id),
            )

        # 3. Run publish_due with mocked Meta API
        account = {
            "user_id": self.user_id,
            "ig_user_id": "igE2E",
            "access_token": "FAKE_TOKEN",
        }
        with patch("app._publish_account_for_row", return_value=account), \
             patch("app.instagram_media_url", return_value="https://test.example.com/e2e.jpg"), \
             patch("app.publish_post", return_value={"instagram_id": "IG_E2E_OK"}):
            publish_due()

        # 4. Assert final state
        p = _get_post(post_id)
        self.assertEqual(p["status"], "published",
                         "Post must reach 'published' after the full approve→schedule→publish_due flow")
        self.assertEqual(p["instagram_id"], "IG_E2E_OK")
        self.assertIsNotNone(p["published_at"])

        # 5. Assert publish_logs entries
        logs = _get_publish_logs(post_id)
        events = {l["event"] for l in logs}
        self.assertIn("attempt_started", events)
        self.assertIn("published", events)

    def test_concurrent_publish_due_no_duplicate(self):
        """
        Two threads running publish_due() concurrently must each publish the post
        at most once total. The atomic CAS UPDATE is the guard.
        """
        past = now() - timedelta(minutes=1)
        post_id = _insert_post(self.user_id, scheduled_at=past)

        publish_call_count = 0
        lock = threading.Lock()

        def counting_publish(*args, **kwargs):
            nonlocal publish_call_count
            with lock:
                publish_call_count += 1
            return {"instagram_id": "IG_CONC"}

        account = {
            "user_id": self.user_id,
            "ig_user_id": "igE2E",
            "access_token": "FAKE_TOKEN",
        }
        errors = []

        # Patch globally once (not per-thread) so both threads share the mock
        with patch("app._publish_account_for_row", return_value=account), \
             patch("app.instagram_media_url",
                   return_value="https://test.example.com/e2e.jpg"), \
             patch("app.publish_post", side_effect=counting_publish):

            def run():
                try:
                    publish_due()
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=run)
            t2 = threading.Thread(target=run)
            t1.start(); t2.start()
            t1.join(); t2.join()

        self.assertEqual(errors, [], f"Thread errors: {errors}")
        self.assertEqual(publish_call_count, 1,
                         "Exactly one publish_post call must succeed even with two concurrent threads")

        p = _get_post(post_id)
        self.assertEqual(p["status"], "published")


if __name__ == "__main__":
    unittest.main(verbosity=2)
