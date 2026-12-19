import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from starlette.requests import Request

import app
import authentication


META_ONE = "meta:one"
META_TWO = "meta:two"

ACCOUNTS = {
    "user-a1": {"ig_user_id": "ig-trend-postal", "username": "trend_postal", "meta": META_ONE},
    "user-a2": {"ig_user_id": "ig-behappy", "username": "behappy", "meta": META_ONE},
    "user-b1": {"ig_user_id": "ig-tech-updates", "username": "tech_updates", "meta": META_TWO},
    "user-legacy": {"ig_user_id": "ig-my-business", "username": "my_business", "meta": None},
}


def make_request(method="GET", headers=None, cookies=None, path="/", query=""):
    request_headers = dict(headers or {})
    if cookies:
        request_headers["cookie"] = "; ".join(
            f"{name}={value}" for name, value in cookies.items()
        )
    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "server": ("trendpilot.example", 443),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": [
            (key.lower().encode("ascii"), value.encode("ascii"))
            for key, value in request_headers.items()
        ],
    })


def _profile(account_id):
    return {
        "id": ACCOUNTS[account_id]["ig_user_id"],
        "username": ACCOUNTS[account_id]["username"],
        "profile_picture_url": f"https://cdn.example/{account_id}.jpg",
        "followers_count": 10,
        "media_count": 2,
    }


class MetaAccountVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "meta-visibility.db"
        self.outputs = Path(self.directory.name) / "outputs"
        self.outputs.mkdir()
        self.db_patch = patch.object(app, "DB", self.database)
        self.outputs_patch = patch.object(app, "OUTPUTS", self.outputs)
        self.environment_patch = patch.dict(os.environ, {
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
        self.environment_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.outputs_patch.stop)
        self.addCleanup(self.environment_patch.stop)
        app.init_db()
        self._seed()

    def _seed(self):
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            for meta_id, display_name in (
                (META_ONE, "Meta Account 1"),
                (META_TWO, "Meta Account 2"),
            ):
                connection.execute(
                    """
                    INSERT INTO meta_authorizations(
                        meta_id,meta_user_id,display_name,created_at,updated_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (meta_id, None, display_name, timestamp, timestamp),
                )
            for user_id, spec in ACCOUNTS.items():
                connection.execute(
                    "INSERT INTO users(id,created_at) VALUES(?,?)",
                    (user_id, timestamp),
                )
                connection.execute(
                    """
                    INSERT INTO instagram_accounts(
                        user_id,ig_user_id,username,profile_picture_url,
                        followers_count,media_count,access_token_ciphertext,
                        token_expires_at,meta_authorization_id,
                        created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        user_id,
                        spec["ig_user_id"],
                        spec["username"],
                        f"https://cdn.example/{user_id}.jpg",
                        10,
                        2,
                        authentication.encrypt_token(f"secret-{user_id}"),
                        None,
                        spec["meta"],
                        timestamp,
                        timestamp,
                    ),
                )
            for post_id, owner, topic, target in (
                (1, META_ONE, "Shared AI draft one", "user-a2"),
                (2, META_ONE, "Shared AI draft two", None),
                (3, META_TWO, "Meta two draft", "user-b1"),
                (4, "user-legacy", "Legacy my_business draft", None),
            ):
                connection.execute(
                    """
                    INSERT INTO posts(
                        id,topic,caption,hashtags,image_path,scheduled_at,status,
                        created_at,owner_user_id,approved_at,explicitly_scheduled,
                        target_account_id
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,1,?)
                    """,
                    (
                        post_id,
                        topic,
                        f"Caption for {topic}",
                        "[]",
                        "https://cdn.example/image.png",
                        (app.now() - timedelta(hours=1)).isoformat(),
                        "approved",
                        timestamp,
                        owner,
                        timestamp,
                        target,
                    ),
                )
            connection.execute(
                """
                INSERT INTO suggested_posts(
                    owner_user_id,suggestion_key,topic,caption,hashtags,image_path,
                    content_category,visual_style,recommendation_reason,
                    ai_reach_potential,performance_source,performance_basis,
                    status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    META_ONE,
                    "shared-suggestion",
                    "Shared AI suggestion",
                    "Shared caption",
                    "[]",
                    "https://cdn.example/suggested.png",
                    "Technology",
                    "Editorial photography",
                    "Shared reason",
                    "High",
                    "trends_only",
                    "trends_only",
                    "suggested",
                    timestamp,
                    timestamp,
                ),
            )
            connection.execute(
                """
                INSERT INTO reel_suggestions(
                    owner_user_id,topic_key,topic,caption,hashtags,status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    META_ONE,
                    "shared-reel",
                    "Shared AI reel",
                    "Shared reel caption",
                    "[]",
                    "ready_for_review",
                    timestamp,
                    timestamp,
                ),
            )

    def _session_cookie(self, workspace, active_account):
        with app.connect() as connection:
            raw_session, _, _ = authentication.create_session(
                connection, workspace, active_account_id=active_account
            )
        return raw_session

    def _auth_request(self, workspace, active_account):
        return make_request(cookies={
            authentication.SESSION_COOKIE: self._session_cookie(workspace, active_account),
        })

    def _user(self, workspace, active_account):
        return {
            "user_id": workspace,
            "active_account_id": active_account,
            "csrf_token": "csrf",
            "ig_user_id": ACCOUNTS[active_account]["ig_user_id"],
            "username": ACCOUNTS[active_account]["username"],
        }

    # Scenario 1 and 2: OAuth connects every Instagram account granted by the
    # active Meta authorization and never duplicates stored accounts.
    def _run_oauth_callback(self, profiles, meta):
        with app.connect() as connection:
            state, nonce = authentication.new_oauth_state(connection)
        response_payload = MagicMock(ok=True)
        response_payload.json.return_value = {
            "access_token": "oauth-secret-token",
            "expires_in": 3600,
        }
        request = make_request(
            path="/auth/instagram/callback",
            query=urlencode({"state": state, "code": "one-time-code"}),
            cookies={authentication.OAUTH_NONCE_COOKIE: nonce},
        )
        with patch.object(app.requests, "get", return_value=response_payload):
            with patch.object(app, "_instagram_profile_for_token", return_value=profiles[0]):
                with patch.object(
                    app,
                    "_instagram_profiles_for_token",
                    return_value=(profiles, {str(p["id"]): "oauth-secret-token" for p in profiles}),
                ):
                    with patch.object(app, "_meta_authorization_for_token", return_value=meta):
                        return app.instagram_oauth_callback(request)

    def test_oauth_connects_multiple_accounts_under_one_meta_authorization(self):
        response = self._run_oauth_callback(
            [_profile("user-a1"), _profile("user-a2")],
            {"id": META_ONE, "display_name": "Meta Account 1"},
        )
        self.assertEqual(response.status_code, 303)
        with app.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM instagram_accounts WHERE meta_authorization_id=? ORDER BY username",
                (META_ONE,),
            ).fetchall()
            usernames = [row["username"] for row in rows]
            self.assertEqual(usernames, ["behappy", "trend_postal"])
            session_row = connection.execute(
                "SELECT user_id,active_account_id FROM auth_sessions ORDER BY created_at DESC"
            ).fetchone()
        self.assertEqual(session_row["user_id"], META_ONE)
        self.assertEqual(ACCOUNTS[session_row["active_account_id"]]["username"], "trend_postal")

        # A repeated OAuth callback for the same Meta authorization must not
        # duplicate any Instagram account rows.
        self._run_oauth_callback(
            [_profile("user-a1"), _profile("user-a2")],
            {"id": META_ONE, "display_name": "Meta Account 1"},
        )
        with app.connect() as connection:
            rows = connection.execute(
                "SELECT ig_user_id FROM instagram_accounts WHERE meta_authorization_id=?",
                (META_ONE,),
            ).fetchall()
        self.assertEqual(sorted(row["ig_user_id"] for row in rows), ["ig-behappy", "ig-trend-postal"])

    def test_oauth_connects_another_meta_authorization_independently(self):
        self._run_oauth_callback(
            [_profile("user-b1")],
            {"id": META_TWO, "display_name": "Meta Account 2"},
        )
        with app.connect() as connection:
            rows = connection.execute(
                "SELECT username FROM instagram_accounts WHERE meta_authorization_id=?",
                (META_TWO,),
            ).fetchall()
        self.assertEqual([row["username"] for row in rows], ["tech_updates"])
        with app.connect() as connection:
            meta_one = connection.execute(
                "SELECT COUNT(*) AS n FROM instagram_accounts WHERE meta_authorization_id=?",
                (META_ONE,),
            ).fetchone()
        self.assertEqual(int(meta_one["n"]), 2)

    # Scenarios 3, 4, and 5: only the active Meta authorization's Instagram
    # usernames are visible, and switching refreshes the list both ways.
    def test_active_meta_authorization_lists_only_its_instagram_accounts(self):
        request = self._auth_request(META_ONE, "user-a1")
        me = app.auth_me(request)
        self.assertTrue(me["authenticated"])
        self.assertEqual(
            sorted(account["username"] for account in me["accounts"]),
            ["behappy", "trend_postal"],
        )
        self.assertEqual(me["account"]["username"], "trend_postal")
        for account in me["accounts"]:
            self.assertNotIn(account["username"], ("tech_updates", "my_business"))

        switch_request = make_request(
            method="POST",
            cookies={
                authentication.SESSION_COOKIE: self._session_cookie(META_ONE, "user-a1"),
            },
        )
        app.set_active_meta_authorization(
            {"meta_id": META_TWO}, switch_request, self._user(META_ONE, "user-a1")
        )

        me_two = app.auth_me(self._auth_request(META_TWO, "user-b1"))
        self.assertTrue(me_two["authenticated"])
        self.assertEqual(
            [account["username"] for account in me_two["accounts"]],
            ["tech_updates"],
        )
        for account in me_two["accounts"]:
            self.assertNotIn(account["username"], ("trend_postal", "behappy", "my_business"))

        app.set_active_meta_authorization(
            {"meta_id": META_ONE},
            make_request(method="POST", cookies={
                authentication.SESSION_COOKIE: self._session_cookie(META_TWO, "user-b1"),
            }),
            self._user(META_TWO, "user-b1"),
        )
        me_back = app.auth_me(self._auth_request(META_ONE, "user-a1"))
        self.assertEqual(
            sorted(account["username"] for account in me_back["accounts"]),
            ["behappy", "trend_postal"],
        )

        active_flags = {
            item["id"]: item["active"] for item in me_back["meta_authorizations"]
        }
        self.assertTrue(active_flags[META_ONE])
        self.assertFalse(active_flags[META_TWO])
        grouped = {
            item["id"]: sorted(
                account["username"] for account in item["accounts"]
            )
            for item in me_back["meta_authorizations"]
        }
        self.assertEqual(grouped[META_ONE], ["behappy", "trend_postal"])
        self.assertEqual(grouped[META_TWO], ["tech_updates"])

    def test_instagram_account_switch_updates_session_and_rejects_cross_meta_targets(self):
        switch_request = make_request(method="POST", cookies={
            authentication.SESSION_COOKIE: self._session_cookie(META_ONE, "user-a1"),
        })
        result = app.set_active_instagram_account(
            {"account_id": "user-a2"}, switch_request, self._user(META_ONE, "user-a1")
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["active_account"]["username"], "behappy")

        me = app.auth_me(self._auth_request(META_ONE, "user-a2"))
        self.assertEqual(me["account"]["username"], "behappy")
        self.assertEqual(me["active_account_id"], "user-a2")

        with self.assertRaises(HTTPException) as error:
            app.set_active_instagram_account(
                {"account_id": "user-b1"},
                make_request(method="POST", cookies={
                    authentication.SESSION_COOKIE: self._session_cookie(META_ONE, "user-a2"),
                }),
                self._user(META_ONE, "user-a2"),
            )
        self.assertEqual(error.exception.status_code, 403)

    def test_account_listing_endpoint_groups_connections_by_meta_authorization(self):
        payload = app.auth_accounts(
            make_request(),
            self._user(META_ONE, "user-a1"),
        )
        self.assertEqual(
            sorted(account["username"] for account in payload["accounts"]),
            ["behappy", "trend_postal"],
        )
        self.assertEqual(payload["active_account"]["username"], "trend_postal")
        grouped = {
            item["id"]: sorted(
                account["username"] for account in item["accounts"]
            )
            for item in payload["meta_authorizations"]
        }
        self.assertEqual(grouped[META_ONE], ["behappy", "trend_postal"])
        self.assertEqual(grouped[META_TWO], ["tech_updates"])

    # Scenario 6: shared AI content stays in the DB across Meta switches;
    # the dashboard scopes posts to the active Instagram account.
    def test_shared_ai_content_survives_meta_account_switches(self):
        def content_counts():
            with app.connect() as connection:
                posts = connection.execute(
                    "SELECT id,owner_user_id FROM posts ORDER BY id"
                ).fetchall()
                suggestions = connection.execute(
                    "SELECT owner_user_id FROM suggested_posts"
                ).fetchall()
                reels = connection.execute(
                    "SELECT owner_user_id FROM reel_suggestions"
                ).fetchall()
            return (
                [(row["id"], row["owner_user_id"]) for row in posts],
                [row["owner_user_id"] for row in suggestions],
                [row["owner_user_id"] for row in reels],
            )

        before = content_counts()

        # user-a2 (behappy) is the primary account for META_ONE (sorted first
        # by username).  It sees posts assigned to it (Post 1, target=user-a2)
        # and unclaimed legacy posts (Post 2, target=None).
        dashboard_behappy = app.dashboard(self._user(META_ONE, "user-a2"))
        self.assertEqual(
            sorted(post["topic"] for post in dashboard_behappy["posts"]),
            ["Shared AI draft one", "Shared AI draft two"],
        )

        # user-a1 (trend_postal) is a secondary account; only posts explicitly
        # assigned to it appear in its dashboard.  None are in the seed, so
        # the list is empty — but the DB records are untouched.
        dashboard_trendpostal = app.dashboard(self._user(META_ONE, "user-a1"))
        self.assertEqual(
            [post["topic"] for post in dashboard_trendpostal["posts"]],
            [],
        )

        # META_TWO's dashboard is completely isolated.
        dashboard_two = app.dashboard(self._user(META_TWO, "user-b1"))
        self.assertEqual(
            [post["topic"] for post in dashboard_two["posts"]],
            ["Meta two draft"],
        )

        # Switching back to behappy still shows its posts.
        dashboard_back = app.dashboard(self._user(META_ONE, "user-a2"))
        self.assertEqual(
            sorted(post["topic"] for post in dashboard_back["posts"]),
            ["Shared AI draft one", "Shared AI draft two"],
        )
        # DB content is never mutated by dashboard reads.
        self.assertEqual(content_counts(), before)

    # Scenario 7: publishing always targets the assigned Instagram account.
    def test_publish_now_targets_assigned_instagram_account(self):
        published = {}

        def publish(post, *, access_token, ig_user_id, image_url=None):
            published["ig_user_id"] = ig_user_id
            published["access_token"] = access_token
            return {"instagram_id": "media-published"}

        with patch.object(app, "publish_post", side_effect=publish), patch.object(app, "log"):
            result = app.publish_now_immediately(
                1, self._user(META_ONE, "user-a1")
            )
        self.assertTrue(result["ok"])
        self.assertEqual(published["ig_user_id"], "ig-behappy")
        self.assertEqual(published["access_token"], "secret-user-a2")
        with app.connect() as connection:
            row = connection.execute(
                "SELECT status,instagram_id,target_account_id FROM posts WHERE id=1"
            ).fetchone()
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["instagram_id"], "media-published")
        self.assertEqual(row["target_account_id"], "user-a2")

    def test_scheduled_publisher_targets_assigned_account_per_workspace(self):
        """The scheduler publishes every past-due approved post to the account
        assigned to that post, falling back to the first available workspace
        account when no explicit target is set.

        Post 1: target=user-a2 → ig-behappy
        Post 2: no target, workspace=META_ONE, first candidate=user-a1 → ig-trend_postal
        Post 3: target=user-b1 → ig-tech-updates
        Post 4: workspace=user-legacy (single account) → ig-my-business
        """
        published = []

        def publish(post, *, access_token, ig_user_id, image_url=None):
            published.append((post["id"], ig_user_id))
            return {"instagram_id": f"media-{post['id']}"}

        with patch.object(app, "AUTO_PUBLISH", False), patch.object(
            app, "publish_post", side_effect=publish
        ), patch.object(
            app, "instagram_media_url", return_value="https://trendpilot.example/media/x.png"
        ), patch.object(app, "log"):
            app.publish_due()

        # All 4 approved past-due posts must have been attempted.
        post_ids_published = sorted(p[0] for p in published)
        self.assertEqual(post_ids_published, [1, 2, 3, 4])

        # Post 1 must use its explicit target (user-a2 / ig-behappy).
        self.assertIn((1, "ig-behappy"), published)
        # Post 3 must use its explicit target (user-b1 / ig-tech-updates).
        self.assertIn((3, "ig-tech-updates"), published)
        # Post 4 must use the legacy single-account workspace.
        self.assertIn((4, "ig-my-business"), published)

        with app.connect() as connection:
            statuses = {
                row["id"]: row["status"]
                for row in connection.execute("SELECT id,status FROM posts").fetchall()
            }
        self.assertEqual(statuses[1], "published")
        self.assertEqual(statuses[2], "published")
        self.assertEqual(statuses[3], "published")
        self.assertEqual(statuses[4], "published")

    # Scenario 8: disconnecting one Meta authorization leaves the other intact.
    def test_disconnecting_one_meta_authorization_preserves_the_other(self):
        with app.connect() as connection:
            connection.execute(
                "UPDATE instagram_accounts SET token_expires_at=? WHERE user_id='user-b1'",
                ("2000-01-01T00:00:00+00:00",),
            )
        with self.assertRaises(HTTPException) as expired:
            app.account_for_owner("user-b1", with_token=True)
        self.assertEqual(expired.exception.status_code, 401)
        active_account = app.account_for_owner("user-a1", with_token=True)
        self.assertEqual(active_account["ig_user_id"], "ig-trend-postal")

        disconnect_request = make_request(method="DELETE", cookies={
            authentication.SESSION_COOKIE: self._session_cookie(META_ONE, "user-a1"),
        })
        result = app.disconnect_meta_authorization(
            META_TWO, disconnect_request, self._user(META_ONE, "user-a1")
        )
        self.assertTrue(result["ok"])
        with app.connect() as connection:
            remaining = connection.execute(
                "SELECT username,meta_authorization_id FROM instagram_accounts ORDER BY username"
            ).fetchall()
            usernames = [row["username"] for row in remaining]
            self.assertEqual(usernames, ["behappy", "my_business", "trend_postal"])
            self.assertTrue(all(row["meta_authorization_id"] in (None, META_ONE) for row in remaining))
            posts = connection.execute(
                "SELECT id,owner_user_id,target_account_id FROM posts ORDER BY id"
            ).fetchall()
            suggestions = connection.execute(
                "SELECT owner_user_id FROM suggested_posts"
            ).fetchall()
            reels = connection.execute(
                "SELECT owner_user_id FROM reel_suggestions"
            ).fetchall()

        self.assertEqual([(row["id"], row["owner_user_id"]) for row in posts], [
            (1, META_ONE), (2, META_ONE), (3, META_TWO), (4, "user-legacy"),
        ])
        self.assertEqual(posts[2]["target_account_id"], None)
        self.assertEqual([row["owner_user_id"] for row in suggestions], [META_ONE])
        self.assertEqual([row["owner_user_id"] for row in reels], [META_ONE])

        me = app.auth_me(self._auth_request(META_ONE, "user-a1"))
        self.assertTrue(me["authenticated"])
        self.assertEqual(me["account"]["username"], "trend_postal")

    # Scenario 9a: per-account post isolation within the same Meta workspace.
    def test_dashboard_isolates_posts_by_active_instagram_account(self):
        """@trend_postal and @behappy must each see only their own posts.

        Seed (from setUp):
          Post 1: owner=META_ONE, target=user-a2 (behappy)
          Post 2: owner=META_ONE, target=None (legacy/unclaimed → primary account)

        workspace_account_rows(META_ONE) orders by (created_at, username), so:
          primary (index 0) = user-a2 "behappy"   (b < t alphabetically)
          secondary (index 1) = user-a1 "trend_postal"

        behappy (primary): sees target=user-a2 AND target=NULL → both posts.
        trend_postal (secondary): sees only target=user-a1 → no posts.
        """
        # behappy is the primary account: owns target=user-a2 and target=NULL.
        dashboard_behappy = app.dashboard(self._user(META_ONE, "user-a2"))
        topics_behappy = sorted(p["topic"] for p in dashboard_behappy["posts"])
        self.assertEqual(topics_behappy, ["Shared AI draft one", "Shared AI draft two"])

        # trend_postal is secondary: no posts are explicitly targeted to it.
        dashboard_trendpostal = app.dashboard(self._user(META_ONE, "user-a1"))
        self.assertEqual([p["topic"] for p in dashboard_trendpostal["posts"]], [])

        # Switching the active session from user-a1 to user-a2 and querying
        # the dashboard returns behappy's posts without touching the DB.
        with app.connect() as connection:
            before = connection.execute(
                "SELECT id,target_account_id FROM posts ORDER BY id"
            ).fetchall()
        dashboard_switched = app.dashboard(self._user(META_ONE, "user-a2"))
        with app.connect() as connection:
            after = connection.execute(
                "SELECT id,target_account_id FROM posts ORDER BY id"
            ).fetchall()
        self.assertEqual(
            [(r["id"], r["target_account_id"]) for r in before],
            [(r["id"], r["target_account_id"]) for r in after],
        )
        self.assertEqual(
            sorted(p["topic"] for p in dashboard_switched["posts"]),
            ["Shared AI draft one", "Shared AI draft two"],
        )

        # META_TWO's account still sees only its own post, fully isolated.
        dashboard_meta2 = app.dashboard(self._user(META_TWO, "user-b1"))
        self.assertEqual(
            [p["topic"] for p in dashboard_meta2["posts"]],
            ["Meta two draft"],
        )

    # Scenario 9 guards: workspace automation follows authenticated Meta
    # authorizations, and legacy single-account workspaces still work.
    def test_authenticated_workspaces_follow_live_sessions_and_tokens(self):
        with app.connect() as connection:
            authentication.create_session(connection, META_ONE, active_account_id="user-a1")
            authentication.create_session(connection, META_TWO, active_account_id="user-b1")
        self.assertEqual(
            sorted(app.authenticated_account_user_ids()),
            sorted([META_ONE, META_TWO]),
        )

        with app.connect() as connection:
            connection.execute(
                "UPDATE instagram_accounts SET token_expires_at=? WHERE meta_authorization_id=?",
                ("2000-01-01T00:00:00+00:00", META_TWO),
            )
        self.assertEqual(app.authenticated_account_user_ids(), [META_ONE])

        with app.connect() as connection:
            connection.execute(
                "UPDATE instagram_accounts SET meta_authorization_id=NULL WHERE user_id IN ('user-a1','user-a2')"
            )
            connection.execute("UPDATE auth_sessions SET user_id='user-legacy', active_account_id='user-legacy'")
        self.assertEqual(app.authenticated_account_user_ids(), ["user-legacy"])


class OwnershipMigrationConflictTests(unittest.TestCase):
    """Regression tests for the production UniqueViolation during OAuth callback.

    The crash happened because UPDATE owner_user_id=workspace on reel_suggestions
    (and suggested_posts) could move a row that creates a duplicate on the
    UNIQUE(owner_user_id, topic_key) / UNIQUE(owner_user_id, suggestion_key)
    constraint when the destination workspace already owns a row with the same key.

    These tests reproduce every conflict scenario and verify that
    _migrate_ownership handles them without raising.
    """

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_patch = patch.object(app, "DB", Path(self.directory.name) / "migration.db")
        self.outputs_patch = patch.object(app, "OUTPUTS", Path(self.directory.name) / "outputs")
        Path(self.directory.name, "outputs").mkdir()
        self.environment_patch = patch.dict(os.environ, {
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
        self.environment_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.outputs_patch.stop)
        self.addCleanup(self.environment_patch.stop)
        app.init_db()
        self.timestamp = app.now().isoformat()
        self._seed_users()

    def _seed_users(self):
        with app.connect() as c:
            for uid in ("legacy-ig-account", "workspace-id"):
                c.execute("INSERT INTO users(id,created_at) VALUES(?,?)", (uid, self.timestamp))

    def _insert_ig_account(self, user_id, ig_user_id, username, meta_id=None):
        with app.connect() as c:
            c.execute(
                """INSERT INTO instagram_accounts(
                    user_id,ig_user_id,username,access_token_ciphertext,
                    meta_authorization_id,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?)""",
                (user_id, ig_user_id, username,
                 authentication.encrypt_token(f"tok-{user_id}"),
                 meta_id, self.timestamp, self.timestamp),
            )

    def _run_migrate(self, source, dest):
        with app.connect() as c:
            app._migrate_ownership(c, source, dest)

    # -------------------------------------------------------------------
    # Production crash reproducer: reel_suggestions duplicate topic_key
    # -------------------------------------------------------------------
    def test_reel_suggestions_duplicate_topic_key_does_not_raise(self):
        """Exact reproduction of the production UniqueViolation."""
        with app.connect() as c:
            for owner, topic_key, topic in (
                ("legacy-ig-account", "ai-trends-2026", "AI Trends 2026"),
                ("workspace-id",      "ai-trends-2026", "AI Trends 2026 (workspace copy)"),
                ("legacy-ig-account", "python-tips",    "Python Tips"),
            ):
                c.execute(
                    """INSERT INTO reel_suggestions(
                        owner_user_id,topic_key,topic,caption,hashtags,
                        status,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)""",
                    (owner, topic_key, topic, "Cap", "[]",
                     "ready_for_review", self.timestamp, self.timestamp),
                )

        # Must not raise psycopg.errors.UniqueViolation or sqlite3.IntegrityError
        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            rows = c.execute(
                "SELECT topic_key FROM reel_suggestions WHERE owner_user_id=? ORDER BY topic_key",
                ("workspace-id",),
            ).fetchall()
        topic_keys = [r["topic_key"] for r in rows]
        # Both unique topic keys must exist under workspace-id.
        self.assertEqual(sorted(topic_keys), ["ai-trends-2026", "python-tips"])
        # No rows must remain under the legacy id.
        with app.connect() as c:
            leftovers = c.execute(
                "SELECT COUNT(*) AS n FROM reel_suggestions WHERE owner_user_id=?",
                ("legacy-ig-account",),
            ).fetchone()
        self.assertEqual(int(leftovers["n"]), 0)

    def test_suggested_posts_duplicate_suggestion_key_does_not_raise(self):
        """Same pattern for suggested_posts (owner_user_id, suggestion_key)."""
        with app.connect() as c:
            for owner, key, topic in (
                ("legacy-ig-account", "trend-sug-001", "Trend Suggestion 1"),
                ("workspace-id",      "trend-sug-001", "Trend Suggestion 1 (dest)"),
                ("legacy-ig-account", "trend-sug-002", "Trend Suggestion 2"),
            ):
                c.execute(
                    """INSERT INTO suggested_posts(
                        owner_user_id,suggestion_key,topic,caption,hashtags,image_path,
                        content_category,visual_style,recommendation_reason,
                        ai_reach_potential,performance_source,performance_basis,
                        status,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (owner, key, topic, "Cap", "[]", "https://cdn.ex/img.png",
                     "Tech", "Editorial", "Reason", "High",
                     "trends_only", "trends_only", "suggested",
                     self.timestamp, self.timestamp),
                )

        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            rows = c.execute(
                "SELECT suggestion_key FROM suggested_posts WHERE owner_user_id=? ORDER BY suggestion_key",
                ("workspace-id",),
            ).fetchall()
        self.assertEqual(
            [r["suggestion_key"] for r in rows],
            ["trend-sug-001", "trend-sug-002"],
        )

    def test_trend_post_generation_duplicate_trend_id_does_not_raise(self):
        with app.connect() as c:
            for owner, trend_id, status in (
                ("legacy-ig-account", 10, "complete"),
                ("workspace-id",      10, "processing"),
                ("legacy-ig-account", 20, "complete"),
            ):
                c.execute(
                    """INSERT INTO trend_post_generation(
                        owner_user_id,trend_id,status,updated_at
                    ) VALUES(?,?,?,?)""",
                    (owner, trend_id, status, self.timestamp),
                )

        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            rows = c.execute(
                "SELECT trend_id FROM trend_post_generation WHERE owner_user_id=? ORDER BY trend_id",
                ("workspace-id",),
            ).fetchall()
        self.assertEqual([r["trend_id"] for r in rows], [10, 20])

    def test_daily_image_generation_usage_duplicate_run_date_does_not_raise(self):
        with app.connect() as c:
            for owner, run_date in (
                ("legacy-ig-account", "2026-12-18"),
                ("workspace-id",      "2026-12-18"),
                ("legacy-ig-account", "2026-12-19"),
            ):
                c.execute(
                    """INSERT INTO daily_image_generation_usage(
                        owner_user_id,run_date,generated_count,reserved_count,updated_at
                    ) VALUES(?,?,0,0,?)""",
                    (owner, run_date, self.timestamp),
                )

        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            rows = c.execute(
                "SELECT run_date FROM daily_image_generation_usage WHERE owner_user_id=? ORDER BY run_date",
                ("workspace-id",),
            ).fetchall()
        self.assertEqual([r["run_date"] for r in rows], ["2026-12-18", "2026-12-19"])

    def test_suggestion_generation_runs_duplicate_run_date_does_not_raise(self):
        with app.connect() as c:
            for owner, run_date in (
                ("legacy-ig-account", "2026-12-18"),
                ("workspace-id",      "2026-12-18"),
                ("legacy-ig-account", "2026-12-19"),
            ):
                c.execute(
                    """INSERT INTO suggestion_generation_runs(
                        owner_user_id,run_date,status,started_at,updated_at
                    ) VALUES(?,?,?,?,?)""",
                    (owner, run_date, "complete", self.timestamp, self.timestamp),
                )

        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            rows = c.execute(
                "SELECT run_date FROM suggestion_generation_runs WHERE owner_user_id=? ORDER BY run_date",
                ("workspace-id",),
            ).fetchall()
        self.assertEqual([r["run_date"] for r in rows], ["2026-12-18", "2026-12-19"])

    def test_cache_tables_with_duplicate_owner_do_not_raise(self):
        with app.connect() as c:
            for cache_table, extra_col, extra_val in (
                ("instagram_performance_cache", "posts_json", "[]"),
                ("instagram_media_snapshot_cache", "posts_json", "[]"),
            ):
                for owner in ("legacy-ig-account", "workspace-id"):
                    c.execute(
                        f"INSERT INTO {cache_table}(owner_user_id,refreshed_at,posts_json) VALUES(?,?,?)",
                        (owner, self.timestamp, "[]"),
                    )
            for owner in ("legacy-ig-account", "workspace-id"):
                for days in (7, 30):
                    c.execute(
                        "INSERT INTO instagram_insights_cache(owner_user_id,days,refreshed_at,response_json) VALUES(?,?,?,?)",
                        (owner, days, self.timestamp, "{}"),
                    )

        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            for cache_table in (
                "instagram_performance_cache",
                "instagram_media_snapshot_cache",
            ):
                count = c.execute(
                    f"SELECT COUNT(*) AS n FROM {cache_table} WHERE owner_user_id=?",
                    ("workspace-id",),
                ).fetchone()["n"]
                self.assertEqual(int(count), 1, f"{cache_table} should have exactly one row")
            insight_days = {
                row["days"]
                for row in c.execute(
                    "SELECT days FROM instagram_insights_cache WHERE owner_user_id=?",
                    ("workspace-id",),
                ).fetchall()
            }
        self.assertEqual(insight_days, {7, 30})

    def test_migration_idempotent_no_conflict_on_second_run(self):
        """Running _migrate_ownership twice must not raise or corrupt data."""
        with app.connect() as c:
            for owner, topic_key in (
                ("legacy-ig-account", "topic-a"),
                ("legacy-ig-account", "topic-b"),
                ("workspace-id",      "topic-c"),
            ):
                c.execute(
                    """INSERT INTO reel_suggestions(
                        owner_user_id,topic_key,topic,caption,hashtags,
                        status,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)""",
                    (owner, topic_key, f"Topic {topic_key}", "Cap", "[]",
                     "ready_for_review", self.timestamp, self.timestamp),
                )

        # First run
        self._run_migrate("legacy-ig-account", "workspace-id")
        # Second run must be a no-op (source is already empty)
        self._run_migrate("legacy-ig-account", "workspace-id")

        with app.connect() as c:
            rows = c.execute(
                "SELECT topic_key FROM reel_suggestions ORDER BY topic_key"
            ).fetchall()
        topic_keys = sorted(r["topic_key"] for r in rows)
        self.assertEqual(topic_keys, ["topic-a", "topic-b", "topic-c"])
        with app.connect() as c:
            all_own_ws = all(
                row["owner_user_id"] == "workspace-id"
                for row in c.execute("SELECT owner_user_id FROM reel_suggestions").fetchall()
            )
        self.assertTrue(all_own_ws)

    def test_migration_same_id_is_noop(self):
        """source_id == dest_id must touch nothing."""
        with app.connect() as c:
            c.execute(
                """INSERT INTO reel_suggestions(
                    owner_user_id,topic_key,topic,caption,hashtags,
                    status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                ("workspace-id", "topic-x", "Topic X", "Cap", "[]",
                 "ready_for_review", self.timestamp, self.timestamp),
            )
        self._run_migrate("workspace-id", "workspace-id")
        with app.connect() as c:
            count = c.execute(
                "SELECT COUNT(*) AS n FROM reel_suggestions WHERE owner_user_id='workspace-id'"
            ).fetchone()["n"]
        self.assertEqual(int(count), 1)

    def test_full_oauth_callback_with_duplicate_reel_does_not_raise(self):
        """End-to-end reproduction: OAuth callback with pre-existing workspace
        reel/suggestion rows having the same keys as legacy account rows."""
        from urllib.parse import urlencode
        # Seed the DB as it would look just before reconnect:
        # a workspace row for 'meta:clash-test' already has reels and suggestions,
        # and the legacy per-IG-account rows have the same topic/suggestion keys.
        workspace = "meta:clash-test"
        legacy_uid = "legacy-clash-ig"
        ig_id = "ig-clash-123"
        with app.connect() as c:
            c.execute("INSERT INTO users(id,created_at) VALUES(?,?)", (workspace, self.timestamp))
            c.execute("INSERT INTO users(id,created_at) VALUES(?,?)", (legacy_uid, self.timestamp))
            c.execute(
                """INSERT INTO meta_authorizations(meta_id,meta_user_id,display_name,created_at,updated_at)
                   VALUES(?,?,?,?,?)""",
                (workspace, None, "Clash Test Meta", self.timestamp, self.timestamp),
            )
            c.execute(
                """INSERT INTO instagram_accounts(
                    user_id,ig_user_id,username,access_token_ciphertext,
                    meta_authorization_id,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?)""",
                (legacy_uid, ig_id, "clash_user",
                 authentication.encrypt_token("old-token"),
                 workspace, self.timestamp, self.timestamp),
            )
            # Pre-existing workspace reel (same topic_key as legacy account)
            c.execute(
                """INSERT INTO reel_suggestions(
                    owner_user_id,topic_key,topic,caption,hashtags,
                    status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (workspace, "clash-topic", "Workspace Reel", "Cap", "[]",
                 "ready_for_review", self.timestamp, self.timestamp),
            )
            # Legacy account reel with the same topic_key — this is what causes
            # the production UniqueViolation
            c.execute(
                """INSERT INTO reel_suggestions(
                    owner_user_id,topic_key,topic,caption,hashtags,
                    status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (legacy_uid, "clash-topic", "Legacy Reel", "Cap", "[]",
                 "trend_discovered", self.timestamp, self.timestamp),
            )
            # Different topic_key on legacy account — must survive migration
            c.execute(
                """INSERT INTO reel_suggestions(
                    owner_user_id,topic_key,topic,caption,hashtags,
                    status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (legacy_uid, "unique-topic", "Unique Legacy Reel", "Cap", "[]",
                 "trend_discovered", self.timestamp, self.timestamp),
            )
            state, nonce = authentication.new_oauth_state(c)

        response_payload = MagicMock(ok=True)
        response_payload.json.return_value = {
            "access_token": "clash-token",
            "expires_in": 3600,
        }
        profile = {
            "id": ig_id,
            "username": "clash_user",
            "profile_picture_url": None,
            "followers_count": 5,
            "media_count": 1,
        }
        from starlette.requests import Request as StarletteRequest
        request = make_request(
            path="/auth/instagram/callback",
            query=urlencode({"state": state, "code": "clash-code"}),
            cookies={authentication.OAUTH_NONCE_COOKIE: nonce},
        )
        with patch.object(app.requests, "get", return_value=response_payload):
            with patch.object(app, "_instagram_profile_for_token", return_value=profile):
                with patch.object(
                    app, "_instagram_profiles_for_token",
                    return_value=([profile], {ig_id: "clash-token"}),
                ):
                    with patch.object(
                        app, "_meta_authorization_for_token",
                        return_value={"id": workspace, "display_name": "Clash Test Meta"},
                    ):
                        # Must not raise
                        response = app.instagram_oauth_callback(request)

        self.assertEqual(response.status_code, 303)
        with app.connect() as c:
            reels = c.execute(
                "SELECT topic_key,owner_user_id FROM reel_suggestions ORDER BY topic_key"
            ).fetchall()
        topic_map = {r["topic_key"]: r["owner_user_id"] for r in reels}
        # Both keys must exist under workspace
        self.assertEqual(topic_map.get("clash-topic"), workspace)
        self.assertEqual(topic_map.get("unique-topic"), workspace)
        # No reels left under legacy uid
        self.assertNotIn(legacy_uid, topic_map.values())


if __name__ == "__main__":
    unittest.main()
