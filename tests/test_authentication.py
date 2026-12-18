import io
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException, Response
from PIL import Image
from starlette.requests import Request

import app
import authentication


USER_A = {"user_id": "user-a"}
USER_B = {"user_id": "user-b"}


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


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Path(self.directory.name) / "auth.db"
        self.outputs = Path(self.directory.name) / "outputs"
        self.outputs.mkdir()
        self.db_patch = patch.object(app, "DB", self.database)
        self.outputs_patch = patch.object(app, "OUTPUTS", self.outputs)
        self.environment_patch = patch.dict(os.environ, {
            "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
            "PUBLIC_BASE_URL": "https://trendpilot.example",
            "META_API_VERSION": "v26.0",
            "SCHEDULER_ENABLED": "false",
        })
        self.db_patch.start()
        self.outputs_patch.start()
        self.environment_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.outputs_patch.stop)
        self.addCleanup(self.environment_patch.stop)
        app.init_db()
        self._create_users_and_posts()

    def tearDown(self):
        self.directory.cleanup()

    def _create_users_and_posts(self):
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            for user_id, instagram_id, username in (
                ("user-a", "instagram-a", "account_a"),
                ("user-b", "instagram-b", "account_b"),
            ):
                connection.execute(
                    "INSERT INTO users(id,created_at) VALUES(?,?)",
                    (user_id, timestamp),
                )
                connection.execute(
                    """
                    INSERT INTO instagram_accounts(
                        user_id,ig_user_id,username,access_token_ciphertext,
                        created_at,updated_at
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        user_id,
                        instagram_id,
                        username,
                        authentication.encrypt_token(f"secret-{user_id}"),
                        timestamp,
                        timestamp,
                    ),
                )
            for user_id, topic, status, image in (
                ("user-a", "A private draft", "pending_approval", "a.png"),
                ("user-b", "B private post", "published", "b.png"),
            ):
                connection.execute(
                    """
                    INSERT INTO posts(
                        topic,caption,hashtags,image_path,status,instagram_id,
                        created_at,owner_user_id
                    ) VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (
                        topic,
                        f"Caption for {topic}",
                        "[]",
                        f"/media/{image}",
                        status,
                        "published-" + user_id if status == "published" else None,
                        timestamp,
                        user_id,
                    ),
                )
        Image.new("RGB", (4, 4), "red").save(self.outputs / "a.png")
        Image.new("RGB", (4, 4), "blue").save(self.outputs / "b.png")

    def test_tokens_are_encrypted_and_session_is_revocable(self):
        with app.connect() as connection:
            raw_session, csrf, _ = authentication.create_session(connection, "user-a")
            stored = connection.execute(
                "SELECT session_hash FROM auth_sessions WHERE user_id=?",
                ("user-a",),
            ).fetchone()
            session = authentication.find_session(connection, raw_session)

        self.assertNotEqual(stored["session_hash"], raw_session)
        self.assertEqual(session["csrf_token"], csrf)
        with app.connect() as connection:
            encrypted = connection.execute(
                "SELECT access_token_ciphertext FROM instagram_accounts WHERE user_id=?",
                ("user-a",),
            ).fetchone()["access_token_ciphertext"]
        self.assertNotIn("secret-user-a", encrypted)
        self.assertEqual(authentication.decrypt_token(encrypted), "secret-user-a")

        with app.connect() as connection:
            authentication.revoke_session(connection, raw_session)
            self.assertIsNone(authentication.find_session(connection, raw_session))

    def test_oauth_state_is_bound_to_browser_nonce_and_single_use(self):
        with app.connect() as connection:
            state, nonce = authentication.new_oauth_state(connection)
            self.assertFalse(authentication.consume_oauth_state(connection, state, "wrong"))
            self.assertTrue(authentication.consume_oauth_state(connection, state, nonce))
            self.assertFalse(authentication.consume_oauth_state(connection, state, nonce))

    def test_oauth_state_failure_reason_identifies_missing_or_mismatched_nonce(self):
        with app.connect() as connection:
            state, nonce = authentication.new_oauth_state(connection)
            self.assertEqual(
                authentication.consume_oauth_state_with_reason(connection, state, ""),
                (False, "missing_nonce_cookie"),
            )
            self.assertEqual(
                authentication.consume_oauth_state_with_reason(connection, state, "wrong"),
                (False, "nonce_mismatch"),
            )
            self.assertEqual(
                authentication.consume_oauth_state_with_reason(connection, state, nonce),
                (True, "validated"),
            )

    def test_oauth_start_sets_secure_host_only_nonce_cookie_on_vercel_callback_host(self):
        public_host = "https://trendpilot-ai-2-frontend.vercel.app"
        request = make_request(
            headers={"host": "trendpilot-ai-2-frontend.vercel.app", "x-forwarded-proto": "https"},
            path="/auth/instagram",
        )
        with patch.dict(os.environ, {
            "PUBLIC_BASE_URL": "https://trendpilot-ai-2-gexk.onrender.com",
            "INSTAGRAM_REDIRECT_URI": public_host + "/auth/instagram/callback",
            "META_APP_ID": "test-app-id",
            "META_LOGIN_CONFIG_ID": "test-config",
        }):
            with self.assertLogs("app", level="INFO") as captured:
                response = app.instagram_oauth_start(request)

        self.assertEqual(response.status_code, 302)
        nonce_cookie = response.headers["set-cookie"]
        self.assertIn("HttpOnly", nonce_cookie)
        self.assertIn("Secure", nonce_cookie)
        self.assertIn("SameSite=lax", nonce_cookie)
        self.assertIn("Path=/", nonce_cookie)
        self.assertNotIn("Domain=", nonce_cookie)
        diagnostic = "\n".join(captured.output)
        self.assertIn("request_scheme=https", diagnostic)
        self.assertIn("forwarded_proto=https", diagnostic)
        self.assertIn("host_matches_callback=True", diagnostic)
        self.assertIn("nonce_cookie_domain=host-only", diagnostic)

    def test_vercel_oauth_callback_is_compatible_with_render_public_base_url(self):
        redirect_uri = "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
        with patch.dict(os.environ, {
            "PUBLIC_BASE_URL": "https://trendpilot-ai-2-gexk.onrender.com",
            "INSTAGRAM_REDIRECT_URI": redirect_uri,
        }):
            self.assertEqual(authentication.oauth_redirect_uri(), redirect_uri)

    def test_oauth_start_url_uses_configured_callback_host(self):
        redirect_uri = "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
        with patch.dict(os.environ, {
            "PUBLIC_BASE_URL": "https://trendpilot-ai-2-gexk.onrender.com",
            "INSTAGRAM_REDIRECT_URI": redirect_uri,
        }):
            self.assertEqual(
                app.instagram_oauth_start_url(),
                {"url": "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram"},
            )

    def test_oauth_callback_logs_state_failure_reason_without_credentials(self):
        nonce_secret = "oauth-nonce-for-diagnostic-test"
        with app.connect() as connection:
            state_secret, _ = authentication.new_oauth_state(connection)
        request = make_request(
            path="/auth/instagram/callback",
            query=urlencode({"state": state_secret}),
            cookies={authentication.OAUTH_NONCE_COOKIE: nonce_secret},
        )

        with self.assertLogs("app", level="WARNING") as captured:
            response = app.instagram_oauth_callback(request)

        diagnostic = "\n".join(captured.output)
        self.assertIn("reason=nonce_mismatch", diagnostic)
        self.assertIn("nonce_cookie_present=True", diagnostic)
        self.assertNotIn(state_secret, diagnostic)
        self.assertNotIn(nonce_secret, diagnostic)
        self.assertEqual(response.status_code, 303)

    def test_oauth_callback_rejects_missing_nonce_cookie(self):
        with app.connect() as connection:
            state_secret, _ = authentication.new_oauth_state(connection)
        request = make_request(
            path="/auth/instagram/callback",
            query=urlencode({"state": state_secret, "code": "must-not-be-used"}),
        )

        with self.assertLogs("app", level="WARNING") as captured:
            response = app.instagram_oauth_callback(request)

        self.assertIn("reason=missing_nonce_cookie", "\n".join(captured.output))
        self.assertEqual(response.status_code, 303)

    def test_oauth_callback_rejects_invalid_nonce_cookie(self):
        with app.connect() as connection:
            state_secret, _ = authentication.new_oauth_state(connection)
        request = make_request(
            path="/auth/instagram/callback",
            query=urlencode({"state": state_secret, "code": "must-not-be-used"}),
            cookies={authentication.OAUTH_NONCE_COOKIE: "invalid-nonce"},
        )

        with self.assertLogs("app", level="WARNING") as captured:
            response = app.instagram_oauth_callback(request)

        self.assertIn("reason=nonce_mismatch", "\n".join(captured.output))
        self.assertEqual(response.status_code, 303)

    def test_instagram_login_uses_the_configured_meta_business_redirect(self):
        redirect_uri = "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
        with patch.dict(os.environ, {
            "PUBLIC_BASE_URL": "https://trendpilot-ai-2-gexk.onrender.com",
            "INSTAGRAM_REDIRECT_URI": redirect_uri,
            "META_APP_ID": "test-app-id",
            "META_LOGIN_CONFIG_ID": "test-config",
        }):
            login_url = urlsplit(authentication.instagram_oauth_url("test-state"))

        self.assertEqual(login_url.netloc, "www.facebook.com")
        query = parse_qs(login_url.query)
        self.assertEqual(query["config_id"], ["test-config"])
        self.assertEqual(query["redirect_uri"], [redirect_uri])
        self.assertEqual(query["state"], ["test-state"])

    def test_invalid_instagram_redirect_uri_is_rejected(self):
        with patch.dict(os.environ, {
            "INSTAGRAM_REDIRECT_URI": "http://example.test/auth/instagram/callback",
        }):
            with self.assertRaisesRegex(RuntimeError, "INSTAGRAM_REDIRECT_URI"):
                authentication.oauth_redirect_uri()

    def test_instagram_redirect_uri_must_be_configured_explicitly(self):
        with patch.dict(os.environ, {"INSTAGRAM_REDIRECT_URI": ""}):
            with self.assertRaisesRegex(RuntimeError, "INSTAGRAM_REDIRECT_URI"):
                authentication.oauth_redirect_uri()

    def test_secure_cookies_follow_forwarded_https_from_production_proxy(self):
        request = make_request(
            headers={"host": "trendpilot-ai-2-frontend.vercel.app", "x-forwarded-proto": "https"},
        )
        self.assertTrue(authentication.secure_cookie_for(request))

    def test_dashboard_and_media_are_scoped_to_the_session_owner(self):
        result_a = app.dashboard(USER_A)
        result_b = app.dashboard(USER_B)
        self.assertEqual([post["topic"] for post in result_a["posts"]], ["A private draft"])
        self.assertEqual([post["topic"] for post in result_b["posts"]], ["B private post"])
        self.assertNotIn("owner_user_id", result_a["posts"][0])

        self.assertTrue(app._owner_has_media("user-a", "a.png"))
        self.assertFalse(app._owner_has_media("user-a", "b.png"))
        request_a = make_request(cookies={
            authentication.SESSION_COOKIE: self._session_cookie("user-a")
        })
        with patch.object(app, "_owner_has_media", side_effect=[False, False]):
            with self.assertRaises(HTTPException) as error:
                app.media("b.png", request_a)
        self.assertEqual(error.exception.status_code, 404)

    def test_dashboard_keeps_posts_visible_when_their_image_is_missing(self):
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            for status in ("pending_approval", "scheduled", "rejected"):
                connection.execute(
                    """INSERT INTO posts(
                        topic,caption,hashtags,image_path,scheduled_at,status,
                        created_at,owner_user_id
                    ) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        f"Missing image {status}",
                        "Post content remains available.",
                        "[]",
                        f"/media/missing-{status}.png",
                        timestamp if status == "scheduled" else None,
                        status,
                        timestamp,
                        "user-a",
                    ),
                )

        dashboard = app.dashboard(USER_A)

        self.assertEqual(
            {post["status"] for post in dashboard["posts"]},
            {"pending_approval", "scheduled", "rejected"},
        )
        self.assertEqual(dashboard["counts"]["pending_approval"], 2)
        self.assertEqual(dashboard["counts"]["scheduled"], 1)
        self.assertEqual(dashboard["counts"]["rejected"], 1)
        self.assertEqual(dashboard["counts"]["total"], 4)

    def test_dashboard_hides_unrelated_legacy_trends_without_deleting_them(self):
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            for topic in ("Kubernetes release improves deployment", "Cricket final results"):
                connection.execute(
                    """
                    INSERT INTO trends(topic,source,url,score,discovered_at,category,hashtags)
                    VALUES(?,?,?,?,?,?,?)
                    """,
                    (topic, "legacy source", "https://example.test", 80, timestamp,
                     "legacy category", "[]"),
                )

        dashboard = app.dashboard(USER_A)

        self.assertEqual(
            [trend["topic"] for trend in dashboard["trends"]],
            ["Kubernetes release improves deployment"],
        )
        with app.connect() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) AS n FROM trends WHERE topic='Cricket final results'"
                ).fetchone()["n"],
                1,
            )

    def test_dashboard_finds_relevant_trends_beyond_recent_legacy_rows(self):
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            connection.execute(
                """INSERT INTO trends(topic,source,url,score,discovered_at,category,hashtags)
                   VALUES(?,?,?,?,?,?,?)""",
                ("Python improves developer tooling", "Google News", "", 80,
                 timestamp, "Programming languages", "[]"),
            )
            for index in range(300):
                connection.execute(
                    """INSERT INTO trends(topic,source,url,score,discovered_at,category,hashtags)
                       VALUES(?,?,?,?,?,?,?)""",
                    (f"Unrelated legacy headline {index}", "legacy source", "", 50,
                     timestamp, "legacy category", "[]"),
                )

        dashboard = app.dashboard(USER_A)

        self.assertIn(
            "Python improves developer tooling",
            [trend["topic"] for trend in dashboard["trends"]],
        )

    def test_dashboard_labels_source_reported_popularity_and_shortens_display_title(self):
        timestamp = app.now().isoformat()
        headline = (
            "AWS announces a major new cloud computing service for software "
            "engineering teams building enterprise applications worldwide"
        )
        with app.connect() as connection:
            connection.execute(
                """
                INSERT INTO trends(topic,source,url,score,discovered_at,category,hashtags)
                VALUES(?,?,?,?,?,?,?)
                """,
                (headline, "Google Trends India", "https://example.test/aws", 2000,
                 timestamp, "Cloud computing", "[]"),
            )
            connection.execute(
                """
                INSERT INTO trends(topic,source,url,score,discovered_at,category,hashtags)
                VALUES(?,?,?,?,?,?,?)
                """,
                ("PostgreSQL announces a release", "Google News Software and IT",
                 "https://example.test/postgres", 80, timestamp, "Databases", "[]"),
            )

        by_topic = {item["topic"]: item for item in app.dashboard(USER_A)["trends"]}

        self.assertLess(len(by_topic[headline]["display_title"]), len(headline))
        self.assertEqual(by_topic[headline]["topic"], headline)
        self.assertEqual(by_topic[headline]["url"], "https://example.test/aws")
        self.assertEqual(by_topic[headline]["popularity"], 2000)
        self.assertEqual(
            by_topic["PostgreSQL announces a release"]["popularity"],
            None,
        )
        self.assertIsNone(by_topic["PostgreSQL announces a release"]["score"])

    def test_signed_media_is_time_limited_and_owner_bound(self):
        signed = urlsplit(app.signed_media_url("user-a", "a.png"))
        signed_query = {key: values[0] for key, values in parse_qs(signed.query).items()}
        self.assertEqual(signed_query["format"], "instagram")
        signed_request = make_request(path="/media/a.png", query=urlencode(signed_query))
        response = app.media("a.png", signed_request)
        self.assertEqual(Path(response.path), self.outputs / "a.png")

        with self.assertRaises(HTTPException) as error:
            app.media("b.png", signed_request)
        self.assertEqual(error.exception.status_code, 404)

    def test_signed_instagram_media_endpoint_serves_jpeg(self):
        Image.new("RGB", (1024, 1536), "navy").save(self.outputs / "a.png")
        signed = urlsplit(app.signed_media_url("user-a", "a.png"))
        signed_query = {key: values[0] for key, values in parse_qs(signed.query).items()}
        signed_request = make_request(
            path="/media/a.png",
            query=urlencode(signed_query),
        )

        response = app.media("a.png", signed_request, format="instagram")

        self.assertEqual(response.media_type, "image/jpeg")
        self.assertTrue(response.body.startswith(b"\xff\xd8\xff"))

    def test_permanent_postgres_image_url_is_direct_jpeg_and_publishable(self):
        from publisher import publish_post

        Image.new("RGB", (1024, 1536), "navy").save(self.outputs / "a.png")
        with patch.object(app.media_storage, "_connect", app.connect), patch.object(
            app.media_storage, "_enabled", True
        ):
            url = app.instagram_media_url("user-a", "a.png")
            parsed = urlsplit(url)
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            self.assertNotIn("expires", query)
            self.assertEqual(query["permanent"], "1")
            # Simulate Render losing its local cache after a restart.
            (self.outputs / "a.png").unlink()

            image_response = app.media(
                "a.png",
                make_request(path="/media/a.png", query=urlsplit(url).query),
                format="instagram",
            )

            self.assertEqual(image_response.media_type, "image/jpeg")
            self.assertEqual(
                image_response.headers["cache-control"],
                "public, max-age=31536000, immutable",
            )
            with Image.open(io.BytesIO(image_response.body)) as decoded:
                decoded.verify()
                self.assertEqual(decoded.format, "JPEG")

            created = MagicMock(ok=True, text="")
            created.json.return_value = {"id": "container-id"}
            published = MagicMock(ok=True, text="")
            published.json.return_value = {"id": "instagram-media-id"}
            with patch.object(
                app.requests, "post", side_effect=[created, published]
            ) as graph_post:
                result = publish_post(
                    {"caption": "A verified image", "hashtags": [], "image_path": "/media/a.png"},
                    access_token="test-token",
                    ig_user_id="instagram-a",
                    image_url=url,
                )

        self.assertEqual(result, {"instagram_id": "instagram-media-id"})
        self.assertEqual(
            graph_post.call_args_list[0].kwargs["data"]["image_url"], url
        )

    def _session_cookie(self, user_id):
        with app.connect() as connection:
            return authentication.create_session(connection, user_id)[0]

    def test_other_users_cannot_read_or_mutate_a_post_by_id(self):
        with app.connect() as connection:
            post_b = connection.execute(
                "SELECT id FROM posts WHERE owner_user_id=?",
                ("user-b",),
            ).fetchone()["id"]

        with patch.object(app, "_instagram_media") as instagram_media:
            with self.assertRaises(HTTPException) as error:
                app.instagram_post_insights(post_b, USER_A)
        self.assertEqual(error.exception.status_code, 404)
        instagram_media.assert_not_called()

        with self.assertRaises(HTTPException) as error:
            app.reject_post(post_b, USER_A)
        self.assertEqual(error.exception.status_code, 404)

        with self.assertRaises(HTTPException) as error:
            app.edit_post(post_b, {"caption": "stolen"}, USER_A)
        self.assertEqual(error.exception.status_code, 404)

    def test_insights_report_disconnected_when_meta_rejects_the_account(self):
        with patch.object(app, "_graph_get", return_value=(None, "Authorization revoked")):
            result = app.instagram_insights(user=USER_A)
        self.assertFalse(result["connected"])
        self.assertEqual(result["reason"], "Authorization revoked")

    def test_insights_use_total_value_data_and_cache_real_media_posts(self):
        published_at = (app.now() - timedelta(days=2)).isoformat()
        account_values = {
            "views": 200,
            "reach": 100,
            "accounts_engaged": 60,
            "likes": 30,
            "comments": 5,
            "shares": 2,
            "saves": 3,
            "total_interactions": 40,
        }
        media_values = {
            "views": 80,
            "reach": 50,
            "shares": 2,
            "saved": 1,
            "total_interactions": 12,
        }
        requests_seen = []

        def graph_response(path, params, token):
            requests_seen.append((path, params, token))
            if path == "instagram-a":
                return ({
                    "id": "instagram-a",
                    "username": "account_a",
                    "followers_count": 150,
                    "media_count": 1,
                }, None)
            if path == "instagram-a/insights":
                metric = params["metric"]
                if metric == "follows_and_unfollows":
                    return ({
                        "data": [{
                            "name": metric,
                            "total_value": {
                                "value": {
                                    "follower_count": 9,
                                    "unfollower_count": 4,
                                },
                            },
                        }],
                    }, None)
                if metric in ("profile_views", "website_clicks"):
                    value = 12 if metric == "profile_views" else 4
                    return ({
                        "data": [{
                            "name": metric,
                            "total_value": {"value": value},
                        }],
                    }, None)
                return ({
                    "data": [
                        {
                            "name": name,
                            "total_value": {"value": account_values[name]},
                        }
                        for name in metric.split(",")
                    ],
                }, None)
            if path == "instagram-a/media":
                return ({
                    "data": [{
                        "id": "media-a",
                        "caption": "Original Instagram caption",
                        "media_type": "IMAGE",
                        "media_url": "https://cdn.example/original.jpg",
                        "timestamp": published_at,
                        "like_count": 9,
                        "comments_count": 2,
                    }, {
                        "id": "media-a",
                        "caption": "Duplicate media row",
                        "media_type": "IMAGE",
                        "media_url": "https://cdn.example/duplicate.jpg",
                        "timestamp": published_at,
                        "like_count": 100,
                        "comments_count": 100,
                    }],
                }, None)
            if path == "media-a/insights":
                return ({
                    "data": [
                        {"name": name, "total_value": {"value": media_values[name]}}
                        for name in params["metric"].split(",")
                    ],
                }, None)
            return None, "Unexpected test Graph request."

        with patch.object(app, "_graph_get", side_effect=graph_response):
            result = app.instagram_insights(days=7, user=USER_A)
            request_count = len(requests_seen)
            range_result = app.instagram_insights(days=30, user=USER_A)
            range_request_count = len(requests_seen)
            ninety_day_result = app.instagram_insights(days=90, user=USER_A)
            ninety_day_request_count = len(requests_seen)
            cached = app.instagram_insights(days=90, user=USER_A)

        self.assertTrue(result["connected"])
        self.assertEqual(result["account"]["followers_count"], 150)
        self.assertEqual(result["metrics"]["views"][-1]["value"], 200)
        self.assertEqual(result["metrics"]["likes"][-1]["value"], 9)
        self.assertEqual(result["metrics"]["comments"][-1]["value"], 2)
        self.assertEqual(result["metrics"]["website_clicks"][-1]["value"], 4)
        self.assertEqual(result["metrics"]["profile_views"][-1]["value"], 12)
        self.assertEqual(result["metrics"]["follower_growth"][-1]["value"], 5)
        self.assertEqual(result["metrics"]["engagement_rate"][-1]["value"], 40)
        self.assertEqual(result["published_posts"][0]["caption"], "Original Instagram caption")
        self.assertEqual(result["published_posts"][0]["insights"]["views"], 80)
        self.assertEqual(len(result["published_posts"]), 1)
        self.assertEqual(result["performance"][0]["date"], published_at[:10])
        self.assertEqual(result["performance"][0]["likes"], 9)
        self.assertNotIn("impressions", result["metrics"])
        self.assertIn(
            "impressions",
            {item["metric"] for item in result["unavailable"]},
        )
        self.assertEqual(range_result["requested_days"], 30)
        self.assertFalse(any(
            "/media" in path or path == "media-a/insights"
            for path, _, _ in requests_seen[request_count:range_request_count]
        ))
        self.assertEqual(ninety_day_result["metrics"]["views"][-1]["value"], 600)
        self.assertEqual(ninety_day_result["metrics"]["website_clicks"][-1]["value"], 12)
        self.assertNotIn("reach", ninety_day_result["metrics"])
        self.assertIn(
            "cannot be summed",
            next(
                item["reason"] for item in ninety_day_result["unavailable"]
                if item["metric"] == "reach"
            ),
        )
        self.assertFalse(any(
            "/media" in path or path == "media-a/insights"
            for path, _, _ in requests_seen[range_request_count:ninety_day_request_count]
        ))
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["metrics"], ninety_day_result["metrics"])
        self.assertEqual(len(requests_seen), ninety_day_request_count)
        account_insight_request = next(
            request for request in requests_seen
            if request[0] == "instagram-a/insights"
            and "," in request[1]["metric"]
        )
        self.assertEqual(account_insight_request[1]["metric_type"], "total_value")

    def test_authentication_and_csrf_are_required(self):
        with self.assertRaises(HTTPException) as error:
            app.require_user(make_request())
        self.assertEqual(error.exception.status_code, 401)

        self.assertEqual(
            app.auth_me(make_request()),
            {"authenticated": False},
        )

        with app.connect() as connection:
            raw_session, csrf, _ = authentication.create_session(connection, "user-a")
        request = make_request(
            method="POST",
            cookies={authentication.SESSION_COOKIE: raw_session},
        )
        with self.assertRaises(HTTPException) as error:
            app.require_user(request)
        self.assertEqual(error.exception.status_code, 403)

        valid_request = make_request(
            method="POST",
            headers={"X-CSRF-Token": csrf},
            cookies={authentication.SESSION_COOKIE: raw_session},
        )
        self.assertEqual(app.require_user(valid_request)["user_id"], "user-a")

        logout_request = make_request(
            method="POST",
            headers={"X-CSRF-Token": csrf},
            cookies={authentication.SESSION_COOKIE: raw_session},
        )
        app.auth_logout(logout_request, Response(), USER_A)
        with self.assertRaises(HTTPException):
            app.require_user(make_request(
                cookies={authentication.SESSION_COOKIE: raw_session}
            ))

    def test_oauth_callback_stores_only_encrypted_token_and_issues_session(self):
        with patch.dict(os.environ, {
            "META_APP_ID": "test-app-id",
            "META_APP_SECRET": "test-app-secret",
            "META_LOGIN_CONFIG_ID": "test-config",
            "INSTAGRAM_REDIRECT_URI": (
                "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
            ),
        }):
            with app.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO posts(topic,caption,status,created_at)
                    VALUES(?,?,?,?)
                    """,
                    ("Legacy draft", "Legacy caption", "pending_approval", app.now().isoformat()),
                )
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
            with patch.object(app.requests, "get", return_value=response_payload) as request_get:
                with patch.object(app, "_instagram_profile_for_token", return_value={
                    "id": "instagram-oauth",
                    "username": "authorized_account",
                    "profile_picture_url": "https://cdn.example/profile.jpg",
                    "followers_count": 12,
                    "media_count": 3,
                }):
                    with patch.object(
                        app,
                        "_instagram_profiles_for_token",
                        return_value=([{
                            "id": "instagram-oauth",
                            "username": "authorized_account",
                            "profile_picture_url": "https://cdn.example/profile.jpg",
                            "followers_count": 12,
                            "media_count": 3,
                        }], {"instagram-oauth": "oauth-secret-token"}),
                    ):
                        with patch.object(
                            app,
                            "_meta_authorization_for_token",
                            return_value={"id": "meta:oauth-test", "display_name": "Meta Test"},
                        ):
                            response = app.instagram_oauth_callback(request)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/#dashboard")
        request_get.assert_called_once()
        self.assertEqual(
            request_get.call_args.args[0],
            "https://graph.facebook.com/v26.0/oauth/access_token",
        )
        self.assertEqual(
            request_get.call_args.kwargs["params"],
            {
                "client_id": "test-app-id",
                "client_secret": "test-app-secret",
                "redirect_uri": (
                    "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
                ),
                "code": "one-time-code",
            },
        )
        self.assertEqual(
            request_get.call_args.kwargs["params"]["redirect_uri"],
            "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback",
        )
        set_cookies = response.headers.getlist("set-cookie")
        session_cookie = next(
            cookie for cookie in set_cookies
            if cookie.startswith(authentication.SESSION_COOKIE + "=")
        )
        self.assertIn("HttpOnly", session_cookie)
        self.assertIn("Secure", session_cookie)
        self.assertIn("SameSite=lax", session_cookie)
        self.assertIn("Path=/", session_cookie)
        self.assertNotIn("Domain=", session_cookie)
        session_value = session_cookie.split("=", 1)[1].split(";", 1)[0]
        refreshed_auth = app.auth_me(make_request(cookies={
            authentication.SESSION_COOKIE: session_value,
        }))
        self.assertTrue(refreshed_auth["authenticated"])
        self.assertEqual(refreshed_auth["account"]["username"], "authorized_account")
        with app.connect() as connection:
            accounts = connection.execute(
                "SELECT * FROM instagram_accounts WHERE ig_user_id=?",
                ("instagram-oauth",),
            ).fetchall()
            self.assertEqual(len(accounts), 1)
            account = accounts[0]
            self.assertEqual(account["meta_authorization_id"], "meta:oauth-test")
            self.assertEqual(
                authentication.decrypt_token(account["access_token_ciphertext"]),
                "oauth-secret-token",
            )
            self.assertNotIn("oauth-secret-token", account["access_token_ciphertext"])
            session_row = connection.execute(
                "SELECT user_id,active_account_id FROM auth_sessions ORDER BY created_at DESC"
            ).fetchone()
            self.assertEqual(session_row["user_id"], "meta:oauth-test")
            self.assertEqual(session_row["active_account_id"], account["user_id"])
            meta_row = connection.execute(
                "SELECT display_name FROM meta_authorizations WHERE meta_id='meta:oauth-test'"
            ).fetchone()
            self.assertEqual(meta_row["display_name"], "Meta Test")
            migrated = connection.execute(
                "SELECT owner_user_id FROM posts WHERE topic='Legacy draft'"
            ).fetchone()
            self.assertEqual(migrated["owner_user_id"], "meta:oauth-test")
            # Rows already owned by another account stay with that account;
            # only unowned legacy rows follow the newly authorized account.
            retained = connection.execute(
                "SELECT owner_user_id FROM posts WHERE topic='A private draft'"
            ).fetchone()
            self.assertEqual(retained["owner_user_id"], "user-a")

    def test_background_automation_targets_only_authenticated_accounts(self):
        timestamp = app.now().isoformat()
        with app.connect() as connection:
            authentication.create_session(connection, "user-a")
            connection.execute(
                "UPDATE instagram_accounts SET token_expires_at=? WHERE user_id='user-b'",
                ("2000-01-01T00:00:00+00:00",),
            )
        self.assertEqual(app.authenticated_account_user_ids(), ["user-a"])

        with app.connect() as connection:
            connection.execute(
                "UPDATE instagram_accounts SET token_expires_at=NULL WHERE user_id='user-b'"
            )
            connection.execute(
                "UPDATE auth_sessions SET expires_at=?",
                ("2000-01-01T00:00:00+00:00",),
            )
        self.assertEqual(app.authenticated_account_user_ids(), [])

    def test_oauth_callback_logs_meta_error_details_without_credentials(self):
        app_secret = "test-app-secret"
        authorization_code = "one-time-code"
        access_token = "response-access-token"
        meta_message = (
            f"Invalid redirect URI; received {app_secret}, {authorization_code}, "
            f"and {access_token}"
        )
        with patch.dict(os.environ, {
            "META_APP_ID": "test-app-id",
            "META_APP_SECRET": app_secret,
            "INSTAGRAM_REDIRECT_URI": (
                "https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback"
            ),
        }):
            with app.connect() as connection:
                state, nonce = authentication.new_oauth_state(connection)
            response_payload = MagicMock(ok=False, status_code=400)
            response_payload.json.return_value = {
                "error": {
                    "message": meta_message,
                    "type": "OAuthException",
                    "code": 100,
                    "error_subcode": 190,
                },
                "access_token": access_token,
            }
            request = make_request(
                path="/auth/instagram/callback",
                query=urlencode({"state": state, "code": authorization_code}),
                cookies={authentication.OAUTH_NONCE_COOKIE: nonce},
            )
            with patch.object(app.requests, "get", return_value=response_payload):
                with self.assertLogs("app", level="ERROR") as captured:
                    response = app.instagram_oauth_callback(request)

        diagnostic = "\n".join(captured.output)
        self.assertIn("status=400", diagnostic)
        self.assertIn("error_type=OAuthException", diagnostic)
        self.assertIn("error_code=100", diagnostic)
        self.assertIn("error_subcode=190", diagnostic)
        self.assertIn("Invalid redirect URI", diagnostic)
        auth_error = parse_qs(urlsplit(response.headers["location"]).query)["auth_error"][0]
        self.assertIn("Invalid redirect URI", auth_error)
        for credential in (app_secret, authorization_code, access_token, nonce):
            self.assertNotIn(credential, diagnostic)
            self.assertNotIn(credential, auth_error)


if __name__ == "__main__":
    unittest.main()
