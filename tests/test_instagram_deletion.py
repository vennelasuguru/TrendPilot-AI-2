import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
from fastapi import HTTPException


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
            app, "account_for_owner", return_value={"access_token": "token"}
        )
        self.account_patch.start()
        self.addCleanup(self.account_patch.stop)

    def add_post(self, status="published", media_id="media-123"):
        with app.connect() as connection:
            connection.execute(
                """INSERT INTO posts(topic,caption,hashtags,image_path,status,instagram_id,
                   created_at,owner_user_id) VALUES(?,?,?,?,?,?,?,?)""",
                ("Test", "Caption", "[]", "image.jpg", status, media_id,
                 "2026-12-11T00:00:00", self.user["user_id"]),
            )
            return connection.execute("SELECT last_insert_rowid()").fetchone()[0]

    def test_success_deletes_from_instagram_then_local_record(self):
        post_id = self.add_post()
        delete_response = Mock(ok=True)
        delete_response.json.return_value = {"success": True}
        permission_response = Mock(ok=True)
        permission_response.json.return_value = {"data": [
            {"permission": "instagram_basic", "status": "granted"},
            {"permission": "instagram_manage_contents", "status": "granted"}
        ]}
        with patch.object(app.requests, "get", return_value=permission_response), patch.object(
            app.requests, "delete", return_value=delete_response
        ) as delete:
            result = app.delete_instagram_post(post_id, self.user)
        self.assertEqual(result["message"], "Instagram post deleted successfully.")
        self.assertIn("media-123", delete.call_args.args[0])
        with app.connect() as connection:
            self.assertIsNone(connection.execute("SELECT id FROM posts WHERE id=?", (post_id,)).fetchone())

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
        with patch.object(app.requests, "get", return_value=permission_response), patch.object(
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
        self.assertEqual(error.exception.status_code, 404)
        permission_get.assert_not_called()
        delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
