import tempfile
import unittest
import requests
from pathlib import Path
from unittest.mock import Mock, patch

import app
from fastapi import HTTPException
from fastapi.testclient import TestClient


class InstagramDeletionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_patch = patch.object(app, "DB", Path(self.directory.name) / "deletion.db")
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        app.init_db()
        self.user = {"user_id": "delete-test-user"}
        self.account_patch = patch.object(
            app, "account_for_owner", return_value={"access_token": "token", "username": "trendpilot_test"}
        )
        self.account_patch.start()
        self.addCleanup(self.account_patch.stop)

    def add_post(self, status="published", media_id="media-123"):
        with app.connect() as connection:
            row = connection.execute(
                """INSERT INTO posts(topic,caption,hashtags,image_path,status,instagram_id,
                   created_at,owner_user_id) VALUES(?,?,?,?,?,?,?,?) RETURNING id""",
                ("Test", "Caption", "[]", "image.jpg", status, media_id,
                 "2026-12-11T00:00:00", self.user["user_id"]),
            ).fetchone()
            return row["id"]

    def test_success_deletes_from_instagram_then_local_record(self):
        post_id = self.add_post()
        other_post_id = self.add_post(media_id="media-456")
        delete_response = Mock(ok=True)
        delete_response.json.return_value = {"success": True}
        permission_response = Mock(ok=True)
        permission_response.json.return_value = {"data": [
            {"permission": "instagram_basic", "status": "granted"},
            {"permission": "instagram_manage_contents", "status": "granted"}
        ]}
        media_response = Mock(ok=True)
        media_response.json.return_value = {"id": "media-123", "username": "trendpilot_test"}
        with patch.object(app.requests, "get", side_effect=[permission_response, media_response]), patch.object(
            app.requests, "delete", return_value=delete_response
        ) as delete:
            result = app.delete_instagram_post(post_id, self.user)
        self.assertEqual(result["message"], "Instagram post deleted successfully.")
        self.assertIn("media-123", delete.call_args.args[0])
        with app.connect() as connection:
            self.assertIsNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (other_post_id,)).fetchone())

    def test_graph_api_failure_preserves_local_record(self):
        post_id = self.add_post()
        response = Mock(ok=False)
        response.status_code = 400
        response.json.return_value = {"error": {"code": 10, "message": "Permission denied"}}
        permission_response = Mock(ok=True)
        permission_response.json.return_value = {"data": [
            {"permission": "instagram_basic", "status": "granted"},
            {"permission": "instagram_manage_contents", "status": "granted"}
        ]}
        media_response = Mock(ok=True)
        media_response.json.return_value = {"id": "media-123", "username": "trendpilot_test"}
        with patch.object(app.requests, "get", side_effect=[permission_response, media_response]), patch.object(
            app.requests, "delete", return_value=response
        ):
            with self.assertRaises(HTTPException):
                app.delete_instagram_post(post_id, self.user)
        with app.connect() as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_unpublished_post_is_rejected_without_instagram_request(self):
        post_id = self.add_post(status="scheduled")
        with patch.object(app.requests, "get") as permission_get, patch.object(app.requests, "delete") as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 409)
        permission_get.assert_not_called()
        delete.assert_not_called()

    def test_media_owned_by_another_instagram_account_is_never_deleted(self):
        post_id = self.add_post()
        permission_response = Mock(ok=True)
        permission_response.json.return_value = {"data": [
            {"permission": "instagram_basic", "status": "granted"},
            {"permission": "instagram_manage_contents", "status": "granted"}
        ]}
        media_response = Mock(ok=True)
        media_response.json.return_value = {"id": "media-123", "username": "another_account"}
        with patch.object(app.requests, "get", side_effect=[permission_response, media_response]), patch.object(
            app.requests, "delete"
        ) as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 403)
        delete.assert_not_called()
        with app.connect() as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_expired_meta_token_preserves_local_record(self):
        post_id = self.add_post()
        permission_response = Mock(ok=False)
        permission_response.json.return_value = {"error": {"code": 190, "message": "Expired token"}}
        with patch.object(app.requests, "get", return_value=permission_response), patch.object(
            app.requests, "delete"
        ) as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 401)
        delete.assert_not_called()
        with app.connect() as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_meta_network_failure_preserves_local_record(self):
        post_id = self.add_post()
        with patch.object(app.requests, "get", side_effect=requests.Timeout("offline")), patch.object(
            app.requests, "delete"
        ) as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 502)
        delete.assert_not_called()
        with app.connect() as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_missing_media_id_preserves_record_without_calling_meta(self):
        post_id = self.add_post(media_id="")
        with patch.object(app.requests, "get") as get, patch.object(app.requests, "delete") as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 409)
        get.assert_not_called()
        delete.assert_not_called()
        with app.connect() as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_remote_only_media_is_rejected_without_meta_request(self):
        with patch.object(app.requests, "get") as get, patch.object(app.requests, "delete") as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post("instagram-987654321", self.user)
        self.assertEqual(error.exception.status_code, 404)
        get.assert_not_called()
        delete.assert_not_called()

    def test_duplicate_media_records_are_rejected_before_meta_request(self):
        post_id = self.add_post()
        self.add_post(media_id="media-123")
        with patch.object(app.requests, "get") as get, patch.object(app.requests, "delete") as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 409)
        get.assert_not_called()
        delete.assert_not_called()

    def test_local_database_failure_is_not_reported_as_success(self):
        post_id = self.add_post()
        with app.connect() as connection:
            if app.USE_POSTGRES:
                connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION prevent_post_delete_fn()
                    RETURNS trigger LANGUAGE plpgsql AS
                    $$ BEGIN RAISE EXCEPTION 'database unavailable'; END $$
                    """
                )
                connection.execute(
                    """
                    CREATE TRIGGER prevent_post_delete
                    BEFORE DELETE ON posts
                    FOR EACH ROW EXECUTE PROCEDURE prevent_post_delete_fn()
                    """
                )
            else:
                connection.execute(
                    """CREATE TRIGGER prevent_post_delete BEFORE DELETE ON posts
                       BEGIN SELECT RAISE(FAIL, 'database unavailable'); END"""
                )
        permission_response = Mock(ok=True)
        permission_response.json.return_value = {"data": [
            {"permission": "instagram_basic", "status": "granted"},
            {"permission": "instagram_manage_contents", "status": "granted"}
        ]}
        media_response = Mock(ok=True)
        media_response.json.return_value = {"id": "media-123", "username": "trendpilot_test"}
        delete_response = Mock(ok=True)
        delete_response.json.return_value = {"success": True}
        with patch.object(app.requests, "get", side_effect=[permission_response, media_response]), patch.object(
            app.requests, "delete", return_value=delete_response
        ):
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 503)
        with app.connect() as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_delete_api_enforces_csrf_and_deletes_selected_record(self):
        post_id = self.add_post()
        with app.connect() as connection:
            connection.execute(
                "INSERT INTO users(id,created_at) VALUES(?,?)",
                (self.user["user_id"], app.now().isoformat()),
            )
            connection.execute(
                """INSERT INTO instagram_accounts(
                       user_id,ig_user_id,username,access_token_ciphertext,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?)""",
                (self.user["user_id"], "instagram-test", "trendpilot_test", "encrypted", app.now().isoformat(), app.now().isoformat()),
            )
            raw_session, csrf_token, _ = app.authentication.create_session(
                connection, self.user["user_id"]
            )
        permission_response = Mock(ok=True)
        permission_response.json.return_value = {"data": [
            {"permission": "instagram_basic", "status": "granted"},
            {"permission": "instagram_manage_contents", "status": "granted"}
        ]}
        media_response = Mock(ok=True)
        media_response.json.return_value = {"id": "media-123", "username": "trendpilot_test"}
        delete_response = Mock(ok=True)
        delete_response.json.return_value = {"success": True}
        with patch.object(app.requests, "get", side_effect=[permission_response, media_response]), patch.object(
            app.requests, "delete", return_value=delete_response
        ):
            client = TestClient(app.app, base_url="https://testserver")
            client.headers["Cookie"] = (
                f"{app.authentication.SESSION_COOKIE}={raw_session}"
            )
            no_csrf = client.delete(
                f"/api/posts/{post_id}/instagram",
            )
            self.assertEqual(no_csrf.status_code, 403)
            response = client.delete(
                f"/api/posts/{post_id}/instagram",
                headers={"X-CSRF-Token": csrf_token},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        with app.connect() as connection:
            self.assertIsNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

    def test_other_users_post_is_not_accessible_or_deleted(self):
        post_id = self.add_post()
        other_user = {"user_id": "other-account"}
        with app.connect() as connection:
            connection.execute("UPDATE posts SET owner_user_id=? WHERE id=?", (other_user["user_id"], post_id))
        with patch.object(app.requests, "get") as get, patch.object(app.requests, "delete") as delete:
            with self.assertRaises(HTTPException) as error:
                app.delete_instagram_post(post_id, self.user)
        self.assertEqual(error.exception.status_code, 404)
        get.assert_not_called()
        delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
