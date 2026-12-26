from __future__ import annotations

import os
import time
from pathlib import Path

import app


def test_cleanup_keeps_referenced_post_and_reel_media_but_expires_rejected_files(tmp_path, monkeypatch):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    monkeypatch.setattr(app, "OUTPUTS", outputs)
    app.init_db()

    post_media = {
        "pending_approval": "pending.jpg",
        "approved": "approved.jpg",
        "scheduled": "scheduled.jpg",
        "publishing": "publishing.jpg",
        "published": "published.jpg",
        "rejected": "rejected.jpg",
    }
    for filename in post_media.values():
        path = outputs / filename
        path.write_bytes(filename.encode())
        app.media_storage.store_file(path, outputs, replace_existing=True)
        os.utime(path, (time.time() - 48 * 3600, time.time() - 48 * 3600))

    reel_final = outputs / "reels" / "owner" / "17" / "final.mp4"
    reel_scene = outputs / "reels" / "owner" / "17" / "scene-1.jpg"
    for path in (reel_final, reel_scene):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(path.name.encode())
        app.media_storage.store_file(path, outputs, replace_existing=True)
        os.utime(path, (time.time() - 48 * 3600, time.time() - 48 * 3600))

    with app.connect() as connection:
        for status, filename in post_media.items():
            connection.execute(
                "INSERT INTO posts(topic,caption,image_path,status,created_at,owner_user_id) "
                "VALUES(?,?,?,?,?,?)",
                (filename, filename, f"/media/{filename}", status,
                 app.now().isoformat(), "cleanup-owner"),
            )
        connection.execute(
            """INSERT INTO reel_suggestions(
                   owner_user_id,topic_key,topic,status,final_video_path,scenes_json,
                   created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?)""",
            ("cleanup-owner", "reel-17", "Reel 17", "published", str(reel_final),
             app.json.dumps([{"image_path": str(reel_scene)}]),
             app.now().isoformat(), app.now().isoformat()),
        )
        connection.execute("UPDATE media_blobs SET updated_at='2000-01-01T00:00:00+00:00'")

    result = app.cleanup_expired_media()

    assert result["blobs_deleted"] == 1
    assert result["files_deleted"] == 1
    assert not (outputs / "rejected.jpg").exists()
    assert reel_final.exists()
    for status, filename in post_media.items():
        if status != "rejected":
            assert (outputs / filename).exists()
    assert reel_final.exists()
    assert reel_scene.exists()
    with app.connect() as connection:
        keys = {
            row["key"] for row in connection.execute("SELECT key FROM media_blobs").fetchall()
        }
    assert "rejected.jpg" not in keys
    assert "pending.jpg" in keys
    assert "reels/owner/17/final.mp4" in keys
    assert "reels/owner/17/scene-1.jpg" in keys
