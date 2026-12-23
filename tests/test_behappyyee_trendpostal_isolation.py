"""Instagram account isolation tests for @behappyyee and @trend_postal.

Both accounts share one Meta authorization. The tests verify that each account
sees and manages only its own posts and that AI-generated shared content
(suggested posts and reel suggestions) stays accessible to both while
publishing targets the right account's token.

These tests run against a local PostgreSQL database (via conftest's
isolated_postgres_schema fixture). Set TRENDPILOT_TEST_DATABASE_URL to a
local PostgreSQL database whose name contains 'test' before running.

Example:
    TRENDPILOT_TEST_DATABASE_URL=postgresql://tp_test:tp_test_pass@localhost/trendpilot_test \\
    pytest tests/test_behappyyee_trendpostal_isolation.py -v
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException

import app
import authentication


# ------------------------------------------------------------------
# Constants — mirrors the two production accounts under one Meta auth
# ------------------------------------------------------------------
META_WORKSPACE = "meta:trendpilot-prod"

# user_id values are internal DB keys; ig_user_id values come from Meta's API.
BEHAPPYYEE_USER_ID = "account-behappyyee"
TRENDPOSTAL_USER_ID = "account-trendpostal"

BEHAPPYYEE_IG_ID = "ig-behappyyee-123"
TRENDPOSTAL_IG_ID = "ig-trendpostal-456"

BEHAPPYYEE_TOKEN = "access-token-behappyyee"
TRENDPOSTAL_TOKEN = "access-token-trendpostal"

# In workspace_account_rows the primary account is sorted first by
# (created_at, username).  Since both are inserted at the same timestamp
# the alphabetical tie-break makes "behappyyee" (b < t) the primary account.
PRIMARY_USER_ID = BEHAPPYYEE_USER_ID
PRIMARY_USERNAME = "behappyyee"
SECONDARY_USER_ID = TRENDPOSTAL_USER_ID
SECONDARY_USERNAME = "trend_postal"


def _make_request(method="GET", cookies=None, path="/"):
    """Build a minimal ASGI/Starlette Request for endpoint calls."""
    from starlette.requests import Request

    headers = []
    if cookies:
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        headers.append((b"cookie", cookie_header.encode("latin-1")))
    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "server": ("trendpilot.example", 443),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
    })


class BehappyyeeTrendPostalIsolationBase(unittest.TestCase):
    """Set up a fresh in-memory SQLite database (or the conftest-injected
    PostgreSQL schema) with both accounts seeded under a shared Meta workspace.
    """

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

        self.database = Path(self.directory.name) / "isolation-test.db"
        self.outputs = Path(self.directory.name) / "outputs"
        self.outputs.mkdir()

        self.db_patch = patch.object(app, "DB", self.database)
        self.outputs_patch = patch.object(app, "OUTPUTS", self.outputs)
        self.env_patch = patch.dict(os.environ, {
            "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
            "PUBLIC_BASE_URL": "https://trendpilot.example",
            "META_API_VERSION": "v26.0",
            "META_APP_ID": "test-app-id",
            "META_APP_SECRET": "test-app-secret",
            "META_LOGIN_CONFIG_ID": "test-config",
            "INSTAGRAM_REDIRECT_URI": (
                "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
            ),
            "SCHEDULER_ENABLED": "false",
        })
        self.db_patch.start()
        self.outputs_patch.start()
        self.env_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.outputs_patch.stop)
        self.addCleanup(self.env_patch.stop)

        app.init_db()
        self._seed()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _seed(self):
        """Insert the Meta workspace, both Instagram accounts, and test posts."""
        ts = app.now().isoformat()
        with app.connect() as c:
            # Meta authorization row
            c.execute(
                """
                INSERT INTO meta_authorizations(
                    meta_id, meta_user_id, display_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (META_WORKSPACE, None, "TrendPilot Production", ts, ts),
            )

            # Both Instagram accounts share the workspace, same created_at so
            # alphabetical sort determines primary vs secondary.
            for user_id, ig_id, username, token in (
                (BEHAPPYYEE_USER_ID, BEHAPPYYEE_IG_ID, "behappyyee", BEHAPPYYEE_TOKEN),
                (TRENDPOSTAL_USER_ID, TRENDPOSTAL_IG_ID, "trend_postal", TRENDPOSTAL_TOKEN),
            ):
                c.execute(
                    "INSERT INTO users(id, created_at) VALUES (?, ?)",
                    (user_id, ts),
                )
                c.execute(
                    """
                    INSERT INTO instagram_accounts(
                        user_id, ig_user_id, username,
                        profile_picture_url, followers_count, media_count,
                        access_token_ciphertext, token_expires_at,
                        meta_authorization_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id, ig_id, username,
                        f"https://cdn.example/{username}.jpg", 500, 50,
                        authentication.encrypt_token(token),
                        None,  # token never expires in tests
                        META_WORKSPACE, ts, ts,
                    ),
                )

        # Seed posts:
        #   Post 10: owned by workspace, explicitly assigned to @behappyyee
        #   Post 20: owned by workspace, explicitly assigned to @trend_postal
        #   Post 30: owned by workspace, no explicit target (legacy/unassigned)
        #   Post 40: owned by workspace, AI-generated shared suggestion (no target)
        for post_id, target, topic in (
            (10, BEHAPPYYEE_USER_ID,  "Behappyyee exclusive post"),
            (20, TRENDPOSTAL_USER_ID, "Trend_postal exclusive post"),
            (30, None,                "Unassigned legacy post"),
            (40, None,                "Second unassigned post"),
        ):
            scheduled = (app.now() - timedelta(hours=1)).isoformat()
            with app.connect() as c:
                c.execute(
                    """
                    INSERT INTO posts(
                        id, topic, caption, hashtags, image_path,
                        scheduled_at, status, created_at, owner_user_id,
                        approved_at, explicitly_scheduled, target_account_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        post_id,
                        topic,
                        f"Caption for {topic}",
                        "[]",
                        "https://cdn.example/image.png",
                        scheduled,
                        "approved",
                        app.now().isoformat(),
                        META_WORKSPACE,
                        app.now().isoformat(),
                        target,
                    ),
                )

        # Seed a shared suggested post owned by the workspace
        with app.connect() as c:
            c.execute(
                """
                INSERT INTO suggested_posts(
                    owner_user_id, suggestion_key, topic, caption, hashtags,
                    image_path, content_category, visual_style,
                    recommendation_reason, ai_reach_potential,
                    performance_source, performance_basis,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    META_WORKSPACE,
                    "shared-ai-suggestion-001",
                    "Shared AI trend topic",
                    "AI-generated caption for both accounts",
                    "[]",
                    "https://cdn.example/ai-suggestion.png",
                    "Lifestyle",
                    "Editorial photography",
                    "High reach topic",
                    "High",
                    "trends_only",
                    "trends_only",
                    "suggested",
                    app.now().isoformat(),
                    app.now().isoformat(),
                ),
            )

            # Seed a shared reel suggestion owned by the workspace
            c.execute(
                """
                INSERT INTO reel_suggestions(
                    owner_user_id, topic_key, topic, caption, hashtags,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    META_WORKSPACE,
                    "shared-reel-trend-001",
                    "Shared AI reel topic",
                    "AI-generated reel caption",
                    "[]",
                    "ready_for_review",
                    app.now().isoformat(),
                    app.now().isoformat(),
                ),
            )

    def _user(self, active_user_id):
        """Return a minimal session-user dict for the given active account."""
        ig_id = (
            BEHAPPYYEE_IG_ID
            if active_user_id == BEHAPPYYEE_USER_ID
            else TRENDPOSTAL_IG_ID
        )
        username = (
            "behappyyee"
            if active_user_id == BEHAPPYYEE_USER_ID
            else "trend_postal"
        )
        return {
            "user_id": META_WORKSPACE,
            "active_account_id": active_user_id,
            "csrf_token": "test-csrf",
            "ig_user_id": ig_id,
            "username": username,
        }

    def _session_cookie(self, active_user_id):
        with app.connect() as c:
            raw, _, _ = authentication.create_session(
                c, META_WORKSPACE, active_account_id=active_user_id
            )
        return raw


class TestAccountOrdering(BehappyyeeTrendPostalIsolationBase):
    """The primary account is determined by (created_at, username) sort order.

    @behappyyee (b) sorts before @trend_postal (t), so behappyyee is primary.
    """

    def test_behappyyee_is_primary_account(self):
        accounts = app.workspace_account_ids(META_WORKSPACE)
        self.assertEqual(accounts[0], BEHAPPYYEE_USER_ID)
        self.assertEqual(accounts[1], TRENDPOSTAL_USER_ID)

    def test_workspace_account_rows_returns_both_accounts(self):
        rows = app.workspace_account_rows(META_WORKSPACE)
        usernames = [r["username"] for r in rows]
        self.assertEqual(sorted(usernames), ["behappyyee", "trend_postal"])


class TestDashboardIsolation(BehappyyeeTrendPostalIsolationBase):
    """@behappyyee and @trend_postal must each see only their own posts."""

    def test_behappyyee_sees_only_its_own_and_unassigned_posts(self):
        """@behappyyee is primary so it owns explicitly-targeted + unclaimed posts."""
        dashboard = app.dashboard(self._user(BEHAPPYYEE_USER_ID))
        topics = sorted(p["topic"] for p in dashboard["posts"])
        # Post 10 (target=behappyyee) + Post 30 and 40 (target=NULL, primary owns these)
        self.assertIn("Behappyyee exclusive post", topics)
        self.assertIn("Unassigned legacy post", topics)
        self.assertIn("Second unassigned post", topics)
        # Post 20 belongs to @trend_postal — must not appear
        self.assertNotIn("Trend_postal exclusive post", topics)

    def test_trendpostal_sees_only_its_own_posts(self):
        """@trend_postal is secondary: only posts explicitly assigned to it."""
        dashboard = app.dashboard(self._user(TRENDPOSTAL_USER_ID))
        topics = [p["topic"] for p in dashboard["posts"]]
        # Only Post 20 is targeted at trend_postal
        self.assertEqual(topics, ["Trend_postal exclusive post"])
        # Unclaimed posts belong to the primary account; must not leak here
        self.assertNotIn("Unassigned legacy post", topics)
        self.assertNotIn("Second unassigned post", topics)
        self.assertNotIn("Behappyyee exclusive post", topics)

    def test_cross_account_data_never_mutated_by_dashboard_reads(self):
        """Reading the dashboard must not alter any post's target_account_id."""
        def snapshot():
            with app.connect() as c:
                return {
                    r["id"]: r["target_account_id"]
                    for r in c.execute(
                        "SELECT id, target_account_id FROM posts ORDER BY id"
                    ).fetchall()
                }

        before = snapshot()
        app.dashboard(self._user(BEHAPPYYEE_USER_ID))
        app.dashboard(self._user(TRENDPOSTAL_USER_ID))
        after = snapshot()
        self.assertEqual(before, after)

    def test_switching_active_account_updates_dashboard_view(self):
        """Switching from @behappyyee to @trend_postal changes visible posts."""
        dashboard_behappy = app.dashboard(self._user(BEHAPPYYEE_USER_ID))
        dashboard_postal = app.dashboard(self._user(TRENDPOSTAL_USER_ID))

        topics_behappy = sorted(p["topic"] for p in dashboard_behappy["posts"])
        topics_postal = sorted(p["topic"] for p in dashboard_postal["posts"])

        # The two dashboards must be disjoint on their exclusive posts
        self.assertIn("Behappyyee exclusive post", topics_behappy)
        self.assertNotIn("Behappyyee exclusive post", topics_postal)
        self.assertIn("Trend_postal exclusive post", topics_postal)
        self.assertNotIn("Trend_postal exclusive post", topics_behappy)


class TestAISuggestionsAreShared(BehappyyeeTrendPostalIsolationBase):
    """AI suggestions and reel suggestions belong to the workspace, not to
    an individual account, so both accounts share the same AI content.
    """

    def test_suggested_post_owned_by_workspace_not_per_account(self):
        with app.connect() as c:
            rows = c.execute(
                "SELECT owner_user_id FROM suggested_posts"
            ).fetchall()
        owners = {r["owner_user_id"] for r in rows}
        # Suggestions must be owned by the workspace, not individual accounts
        self.assertEqual(owners, {META_WORKSPACE})
        self.assertNotIn(BEHAPPYYEE_USER_ID, owners)
        self.assertNotIn(TRENDPOSTAL_USER_ID, owners)

    def test_reel_suggestion_owned_by_workspace_not_per_account(self):
        with app.connect() as c:
            rows = c.execute(
                "SELECT owner_user_id FROM reel_suggestions"
            ).fetchall()
        owners = {r["owner_user_id"] for r in rows}
        self.assertEqual(owners, {META_WORKSPACE})
        self.assertNotIn(BEHAPPYYEE_USER_ID, owners)
        self.assertNotIn(TRENDPOSTAL_USER_ID, owners)

    def test_account_switch_does_not_delete_shared_ai_content(self):
        """Switching the active account must not delete any workspace content."""
        def counts():
            with app.connect() as c:
                n_sugg = c.execute(
                    "SELECT COUNT(*) AS n FROM suggested_posts WHERE owner_user_id=?",
                    (META_WORKSPACE,),
                ).fetchone()["n"]
                n_reel = c.execute(
                    "SELECT COUNT(*) AS n FROM reel_suggestions WHERE owner_user_id=?",
                    (META_WORKSPACE,),
                ).fetchone()["n"]
            return int(n_sugg), int(n_reel)

        before = counts()
        # Read dashboards for both accounts
        app.dashboard(self._user(BEHAPPYYEE_USER_ID))
        app.dashboard(self._user(TRENDPOSTAL_USER_ID))
        after = counts()
        self.assertEqual(before, after, "AI content counts changed during dashboard reads")


class TestPublishingTargetsCorrectAccount(BehappyyeeTrendPostalIsolationBase):
    """publish_now_immediately must use the token of the account assigned to
    the post, not the caller's active account.
    """

    def test_publishing_post_10_uses_behappyyee_token(self):
        """Post 10 is explicitly assigned to @behappyyee; its token must be used."""
        published = {}

        def mock_publish(post, *, access_token, ig_user_id, image_url=None):
            published["ig_user_id"] = ig_user_id
            published["access_token"] = access_token
            return {"instagram_id": "pub-behappyyee"}

        with patch.object(app, "publish_post", side_effect=mock_publish), \
                patch.object(app, "log"):
            result = app.publish_now_immediately(10, self._user(BEHAPPYYEE_USER_ID))

        self.assertTrue(result["ok"])
        self.assertEqual(published["ig_user_id"], BEHAPPYYEE_IG_ID)
        self.assertEqual(published["access_token"], BEHAPPYYEE_TOKEN)

    def test_publishing_post_20_uses_trendpostal_token(self):
        """Post 20 is explicitly assigned to @trend_postal; its token must be used."""
        published = {}

        def mock_publish(post, *, access_token, ig_user_id, image_url=None):
            published["ig_user_id"] = ig_user_id
            published["access_token"] = access_token
            return {"instagram_id": "pub-trendpostal"}

        with patch.object(app, "publish_post", side_effect=mock_publish), \
                patch.object(app, "log"):
            result = app.publish_now_immediately(20, self._user(TRENDPOSTAL_USER_ID))

        self.assertTrue(result["ok"])
        self.assertEqual(published["ig_user_id"], TRENDPOSTAL_IG_ID)
        self.assertEqual(published["access_token"], TRENDPOSTAL_TOKEN)

    def test_scheduler_publishes_each_post_to_its_assigned_account(self):
        """publish_due must route every post to the token of its target account."""
        published = {}

        def mock_publish(post, *, access_token, ig_user_id, image_url=None):
            published[post["id"]] = {"ig_user_id": ig_user_id, "token": access_token}
            return {"instagram_id": f"sched-{post['id']}"}

        with patch.object(app, "AUTO_PUBLISH", False), \
                patch.object(app, "publish_post", side_effect=mock_publish), \
                patch.object(
                    app, "instagram_media_url",
                    return_value="https://trendpilot.example/media/img.png",
                ), \
                patch.object(app, "log"):
            app.publish_due()

        # Post 10 → @behappyyee
        self.assertIn(10, published)
        self.assertEqual(published[10]["ig_user_id"], BEHAPPYYEE_IG_ID)
        self.assertEqual(published[10]["token"], BEHAPPYYEE_TOKEN)

        # Post 20 → @trend_postal
        self.assertIn(20, published)
        self.assertEqual(published[20]["ig_user_id"], TRENDPOSTAL_IG_ID)
        self.assertEqual(published[20]["token"], TRENDPOSTAL_TOKEN)

        # Posts 30 and 40 have no explicit target; publish_due falls back to
        # the first available account in the workspace (@behappyyee).
        self.assertIn(30, published)
        self.assertEqual(published[30]["ig_user_id"], BEHAPPYYEE_IG_ID)
        self.assertIn(40, published)
        self.assertEqual(published[40]["ig_user_id"], BEHAPPYYEE_IG_ID)


class TestSessionAndAccountSwitching(BehappyyeeTrendPostalIsolationBase):
    """Session switches must stay within the workspace and reject cross-workspace targets."""

    def test_session_reports_correct_active_account(self):
        """auth_me must reflect the account the session was created with."""
        request = _make_request(
            cookies={authentication.SESSION_COOKIE: self._session_cookie(BEHAPPYYEE_USER_ID)}
        )
        me = app.auth_me(request)
        self.assertTrue(me["authenticated"])
        self.assertEqual(me["account"]["username"], "behappyyee")
        self.assertEqual(me["active_account_id"], BEHAPPYYEE_USER_ID)

        request2 = _make_request(
            cookies={authentication.SESSION_COOKIE: self._session_cookie(TRENDPOSTAL_USER_ID)}
        )
        me2 = app.auth_me(request2)
        self.assertTrue(me2["authenticated"])
        self.assertEqual(me2["account"]["username"], "trend_postal")
        self.assertEqual(me2["active_account_id"], TRENDPOSTAL_USER_ID)

    def test_switch_to_sibling_account_succeeds(self):
        """Switching from @behappyyee to @trend_postal must succeed."""
        cookie = self._session_cookie(BEHAPPYYEE_USER_ID)
        request = _make_request(method="POST", cookies={authentication.SESSION_COOKIE: cookie})
        result = app.set_active_instagram_account(
            {"account_id": TRENDPOSTAL_USER_ID},
            request,
            self._user(BEHAPPYYEE_USER_ID),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["active_account"]["username"], "trend_postal")

    def test_switch_to_account_from_different_workspace_raises_403(self):
        """Switching to an account that belongs to a different Meta workspace must fail."""
        # Create an unrelated workspace and account
        ts = app.now().isoformat()
        with app.connect() as c:
            c.execute(
                """
                INSERT INTO meta_authorizations(meta_id, meta_user_id, display_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("meta:other-workspace", None, "Other Brand", ts, ts),
            )
            c.execute("INSERT INTO users(id, created_at) VALUES (?, ?)", ("other-brand-uid", ts))
            c.execute(
                """
                INSERT INTO instagram_accounts(
                    user_id, ig_user_id, username,
                    access_token_ciphertext, meta_authorization_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "other-brand-uid", "ig-other-brand", "other_brand",
                    authentication.encrypt_token("other-token"),
                    "meta:other-workspace", ts, ts,
                ),
            )

        cookie = self._session_cookie(BEHAPPYYEE_USER_ID)
        request = _make_request(method="POST", cookies={authentication.SESSION_COOKIE: cookie})
        with self.assertRaises(HTTPException) as ctx:
            app.set_active_instagram_account(
                {"account_id": "other-brand-uid"},
                request,
                self._user(BEHAPPYYEE_USER_ID),
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_both_accounts_appear_in_workspace_listing(self):
        """The accounts listing must show both @behappyyee and @trend_postal."""
        payload = app.auth_accounts(
            _make_request(),
            self._user(BEHAPPYYEE_USER_ID),
        )
        usernames = sorted(a["username"] for a in payload["accounts"])
        self.assertEqual(usernames, ["behappyyee", "trend_postal"])

    def test_account_listing_active_indicator_reflects_session(self):
        """The listing's active_account must match the session's active account."""
        payload_behappy = app.auth_accounts(
            _make_request(),
            self._user(BEHAPPYYEE_USER_ID),
        )
        self.assertEqual(payload_behappy["active_account"]["username"], "behappyyee")

        payload_postal = app.auth_accounts(
            _make_request(),
            self._user(TRENDPOSTAL_USER_ID),
        )
        self.assertEqual(payload_postal["active_account"]["username"], "trend_postal")


class TestDisconnectPreservesOtherAccount(BehappyyeeTrendPostalIsolationBase):
    """Disconnecting one account must not delete the other or its posts."""

    def test_disconnect_trendpostal_leaves_behappyyee_intact(self):
        disconnect_request = _make_request(
            method="DELETE",
            cookies={authentication.SESSION_COOKIE: self._session_cookie(BEHAPPYYEE_USER_ID)},
        )
        result = app.disconnect_instagram_account(
            TRENDPOSTAL_USER_ID, disconnect_request, self._user(BEHAPPYYEE_USER_ID)
        )
        self.assertTrue(result["ok"])

        # @behappyyee must still be connected
        account = app.account_for_owner(BEHAPPYYEE_USER_ID, with_token=True)
        self.assertEqual(account["username"], "behappyyee")

        # @trend_postal must be gone
        with self.assertRaises(HTTPException) as ctx:
            app.account_for_owner(TRENDPOSTAL_USER_ID)
        self.assertEqual(ctx.exception.status_code, 401)

        # Post 10 (behappyyee's) must still exist; Post 20's target is cleared
        with app.connect() as c:
            post10 = c.execute(
                "SELECT target_account_id FROM posts WHERE id=10"
            ).fetchone()
            post20 = c.execute(
                "SELECT target_account_id FROM posts WHERE id=20"
            ).fetchone()
        self.assertEqual(post10["target_account_id"], BEHAPPYYEE_USER_ID)
        # Disconnecting trend_postal clears its explicit target on post 20
        self.assertIsNone(post20["target_account_id"])

    def test_disconnect_behappyyee_leaves_trendpostal_intact(self):
        disconnect_request = _make_request(
            method="DELETE",
            cookies={authentication.SESSION_COOKIE: self._session_cookie(BEHAPPYYEE_USER_ID)},
        )
        # Disconnect @behappyyee
        result = app.disconnect_instagram_account(
            BEHAPPYYEE_USER_ID, disconnect_request, self._user(BEHAPPYYEE_USER_ID)
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["active_account_id"], TRENDPOSTAL_USER_ID)

        # @trend_postal must still work
        account = app.account_for_owner(TRENDPOSTAL_USER_ID, with_token=True)
        self.assertEqual(account["username"], "trend_postal")

        # @behappyyee is gone
        with self.assertRaises(HTTPException) as ctx:
            app.account_for_owner(BEHAPPYYEE_USER_ID)
        self.assertEqual(ctx.exception.status_code, 401)


class TestDataIntegrityNeverLost(BehappyyeeTrendPostalIsolationBase):
    """No existing post, suggestion, or reel is silently lost during normal use."""

    def test_total_post_count_unchanged_after_multiple_dashboard_reads(self):
        def total_posts():
            with app.connect() as c:
                return c.execute("SELECT COUNT(*) AS n FROM posts").fetchone()["n"]

        before = int(total_posts())
        for _ in range(3):
            app.dashboard(self._user(BEHAPPYYEE_USER_ID))
            app.dashboard(self._user(TRENDPOSTAL_USER_ID))
        self.assertEqual(int(total_posts()), before)

    def test_post_owner_user_id_always_workspace_not_per_account(self):
        """Posts must remain owned by the workspace, never re-parented to an account."""
        with app.connect() as c:
            rows = c.execute(
                "SELECT id, owner_user_id FROM posts ORDER BY id"
            ).fetchall()
        for row in rows:
            self.assertEqual(
                row["owner_user_id"],
                META_WORKSPACE,
                f"Post {row['id']} has incorrect owner: {row['owner_user_id']}",
            )

    def test_all_seed_posts_present_after_account_operations(self):
        """All four seeded posts must exist after switching accounts and reading dashboards."""
        # Perform several account operations
        app.dashboard(self._user(BEHAPPYYEE_USER_ID))
        app.dashboard(self._user(TRENDPOSTAL_USER_ID))
        app.workspace_account_ids(META_WORKSPACE)

        with app.connect() as c:
            ids = sorted(
                r["id"]
                for r in c.execute("SELECT id FROM posts ORDER BY id").fetchall()
            )
        self.assertEqual(ids, [10, 20, 30, 40])


if __name__ == "__main__":
    unittest.main()
