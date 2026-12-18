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

    # Scenario 6: shared AI content stays available across Meta switches.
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
        user_one = self._user(META_ONE, "user-a1")
        dashboard_one = app.dashboard(user_one)
        self.assertEqual(
            sorted(post["topic"] for post in dashboard_one["posts"]),
            ["Shared AI draft one", "Shared AI draft two"],
        )

        dashboard_two = app.dashboard(self._user(META_TWO, "user-b1"))
        self.assertEqual(
            [post["topic"] for post in dashboard_two["posts"]],
            ["Meta two draft"],
        )

        dashboard_back = app.dashboard(user_one)
        self.assertEqual(
            sorted(post["topic"] for post in dashboard_back["posts"]),
            ["Shared AI draft one", "Shared AI draft two"],
        )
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


if __name__ == "__main__":
    unittest.main()
