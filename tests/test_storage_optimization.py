from __future__ import annotations

from unittest.mock import patch

import pytest

import app
import media_storage


class _Cursor:
    def __init__(self, *, row=None, rows=None, rowcount=0):
        self.row = row
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return self.handler(sql, params)


@pytest.mark.no_postgres_fixture
def test_is_ephemeral_media_filters_only_intermediate_and_wav():
    assert media_storage.is_ephemeral_media("source.mp4") is True
    assert media_storage.is_ephemeral_media("reels/owner/1/source.mp4") is True
    assert media_storage.is_ephemeral_media("voiceover.wav") is True
    assert media_storage.is_ephemeral_media("background-music.WAV") is True

    assert media_storage.is_ephemeral_media("final.mp4") is False
    assert media_storage.is_ephemeral_media("reels/owner/1/final.mp4") is False
    assert media_storage.is_ephemeral_media("scene-1.jpg") is False
    assert media_storage.is_ephemeral_media("thumbnail.jpg") is False
    assert media_storage.is_ephemeral_media("post.jpg") is False


@pytest.mark.no_postgres_fixture
def test_store_file_and_sync_tree_skip_ephemeral_files(tmp_path):
    outputs = tmp_path / "outputs"
    reel_dir = outputs / "reels" / "owner" / "10"
    reel_dir.mkdir(parents=True)
    source = reel_dir / "source.mp4"
    voice = reel_dir / "voiceover.wav"
    music = reel_dir / "background-music.wav"
    final = reel_dir / "final.mp4"
    thumb = reel_dir / "thumbnail.jpg"
    for p in (source, voice, music, final, thumb):
        p.write_bytes(p.name.encode())

    inserted_keys = []

    def handler(sql, params):
        if "SELECT octet_length(content)" in sql:
            return _Cursor(row=None)
        if "INSERT INTO media_blobs" in sql:
            inserted_keys.append(params[0])
            return _Cursor(rowcount=1)
        return _Cursor(rowcount=1)

    original_connect = media_storage._connect
    original_enabled = media_storage._enabled
    try:
        media_storage.configure(lambda: _Conn(handler), True)
        assert media_storage.store_file(source, outputs, replace_existing=True) is False
        assert media_storage.store_file(voice, outputs, replace_existing=True) is False
        assert media_storage.store_file(music, outputs, replace_existing=True) is False

        stored, errors = media_storage.sync_tree(reel_dir, outputs, replace_existing=True)
        assert errors == []
        assert stored == 2
        assert set(inserted_keys) == {
            "reels/owner/10/final.mp4",
            "reels/owner/10/thumbnail.jpg",
        }
    finally:
        media_storage.configure(original_connect, original_enabled)


@pytest.mark.no_postgres_fixture
def test_store_file_skips_unchanged_duplicate_write(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    img = outputs / "same.jpg"
    img.write_bytes(b"hello-world")

    writes = []

    def handler(sql, params):
        if "SELECT content FROM media_blobs" in sql:
            return _Cursor(row={"content": b"hello-world"})
        if "INSERT INTO media_blobs" in sql:
            writes.append(params[0])
        return _Cursor(rowcount=1)

    original_connect = media_storage._connect
    original_enabled = media_storage._enabled
    try:
        media_storage.configure(lambda: _Conn(handler), True)
        assert media_storage.store_file(img, outputs, replace_existing=True) is False
        assert writes == []
    finally:
        media_storage.configure(original_connect, original_enabled)


@pytest.mark.no_postgres_fixture
def test_remove_ephemeral_reel_files_keeps_final_and_images(tmp_path):
    folder = tmp_path / "reel"
    folder.mkdir()
    for name in ("source.mp4", "voiceover.wav", "background-music.wav", "final.mp4", "scene-1.jpg", "thumbnail.jpg", "subtitles.srt"):
        (folder / name).write_bytes(b"data")

    removed = app._remove_ephemeral_reel_files(folder)
    assert removed == 3
    assert not (folder / "source.mp4").exists()
    assert not (folder / "voiceover.wav").exists()
    assert not (folder / "background-music.wav").exists()
    assert (folder / "final.mp4").exists()
    assert (folder / "scene-1.jpg").exists()
    assert (folder / "thumbnail.jpg").exists()
    assert (folder / "subtitles.srt").exists()


@pytest.mark.no_postgres_fixture
def test_cleanup_skips_duplicate_concurrent_execution():
    assert app._cleanup_lock.acquire(blocking=False)
    try:
        result = app.cleanup_expired_media()
        assert result["skipped"] is True
        assert result["blobs_deleted"] == 0
    finally:
        app._cleanup_lock.release()


@pytest.mark.no_postgres_fixture
def test_cleanup_prunes_rejected_posts_trend_history_and_activity(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    executed = []

    def handler(sql, params):
        executed.append((sql, params))
        if "SELECT image_path,status FROM posts" in sql:
            return _Cursor(rows=[
                {"image_path": "/media/keep.jpg", "status": "published"},
                {"image_path": "/media/reject.jpg", "status": "rejected"},
            ])
        if "SELECT image_path,status FROM suggested_posts" in sql:
            return _Cursor(rows=[])
        if "FROM reel_suggestions" in sql:
            return _Cursor(rows=[])
        if "SELECT id FROM posts WHERE lower(status)='rejected'" in sql:
            return _Cursor(rows=[{"id": 99}])
        if "DELETE FROM posts" in sql:
            return _Cursor(rowcount=1)
        if "DELETE FROM trend_history" in sql:
            return _Cursor(rowcount=12)
        if "DELETE FROM activity" in sql:
            return _Cursor(rowcount=5)
        if "SELECT COUNT(*) AS cnt FROM trend_history" in sql:
            return _Cursor(row={"cnt": 100})
        if "SELECT COUNT(*) AS cnt FROM activity" in sql:
            return _Cursor(row={"cnt": 50})
        return _Cursor(rowcount=0)

    with patch.object(app, "OUTPUTS", outputs), \
         patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
         patch.object(app.media_storage, "enabled", return_value=False):
        result = app.cleanup_expired_media()

    assert result["rejected_posts_deleted"] == 1
    assert result["trend_history_deleted"] == 12
    assert result["activity_deleted"] == 5
    assert any("DELETE FROM trend_history" in sql for sql, _ in executed)
    assert any("DELETE FROM activity" in sql for sql, _ in executed)


@pytest.mark.no_postgres_fixture
def test_storage_usage_report_emits_warnings():
    def handler(sql, params):
        if "pg_database_size" in sql:
            return _Cursor(row={"bytes": 500 * 1024 * 1024})
        if "FROM media_blobs" in sql:
            return _Cursor(row={"cnt": 50, "bytes": 350 * 1024 * 1024})
        return _Cursor(row={"cnt": 10})

    with patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
         patch.object(app, "USE_POSTGRES", True), \
         patch.object(app.media_storage, "enabled", return_value=True), \
         patch.object(app, "STORAGE_WARN_MB", 400), \
         patch.object(app, "MEDIA_BLOBS_WARN_MB", 300):
        report = app.get_storage_usage_report()

    assert len(report["warnings"]) == 2
    assert "Database size" in report["warnings"][0]
    assert "media_blobs raw size" in report["warnings"][1]


@pytest.mark.no_postgres_fixture
def test_cleanup_never_deletes_shared_media_or_reel_linked_rejected_post(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    shared_img = outputs / "shared.jpg"
    shared_img.write_bytes(b"shared")
    reel_scene = outputs / "reels" / "owner" / "5" / "scene-1.jpg"
    reel_scene.parent.mkdir(parents=True)
    reel_scene.write_bytes(b"scene")

    deleted_post_ids = []
    deleted_blob_keys = []

    def handler(sql, params):
        if "SELECT image_path,status FROM posts" in sql:
            return _Cursor(rows=[
                {"image_path": "/media/shared.jpg", "status": "rejected"},
                {"image_path": "/media/shared.jpg", "status": "published"},
            ])
        if "SELECT image_path,status FROM suggested_posts" in sql:
            return _Cursor(rows=[])
        if "FROM reel_suggestions" in sql:
            return _Cursor(rows=[{
                "status": "ready_for_review",
                "linked_post_id": 77,
                "video_path": None,
                "voiceover_path": None,
                "subtitles_path": None,
                "final_video_path": None,
                "thumbnail_path": None,
                "scenes_json": f'[{{"image_path": "{str(reel_scene).replace(chr(92), chr(92)*2)}"}}]',
            }])
        if "SELECT key,updated_at FROM media_blobs" in sql:
            return _Cursor(rows=[
                {"key": "shared.jpg", "updated_at": "2000-01-01T00:00:00+00:00"},
                {"key": "reels/owner/5/scene-1.jpg", "updated_at": "2000-01-01T00:00:00+00:00"},
            ])
        if "SELECT id FROM posts WHERE lower(status)='rejected'" in sql:
            return _Cursor(rows=[{"id": 77}, {"id": 88}])
        if "DELETE FROM posts" in sql:
            deleted_post_ids.append(params[0])
            return _Cursor(rowcount=1)
        if "SELECT COUNT(*) AS cnt" in sql:
            return _Cursor(row={"cnt": 0})
        return _Cursor(rowcount=0)

    with patch.object(app, "OUTPUTS", outputs), \
         patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
         patch.object(app.media_storage, "enabled", return_value=True), \
         patch.object(app.media_storage, "store_file", return_value=False), \
         patch.object(app.media_storage, "delete_keys", side_effect=lambda keys: deleted_blob_keys.extend(keys) or len(keys)):
        result = app.cleanup_expired_media()

    assert deleted_blob_keys == []
    assert shared_img.exists()
    assert reel_scene.exists()
    assert 77 not in deleted_post_ids
    assert deleted_post_ids == [88]
    assert result["blobs_deleted"] == 0
    assert result["rejected_posts_deleted"] == 1


@pytest.mark.no_postgres_fixture
def test_store_file_updates_different_content_with_same_size(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    img = outputs / "same.jpg"
    img.write_bytes(b"image-data-A")
    stored = {"content": b"image-data-B"}
    writes = []
    def handler(sql, params):
        if "SELECT content FROM media_blobs" in sql:
            return _Cursor(row=stored.copy())
        if "INSERT INTO media_blobs" in sql:
            writes.append(params[1])
        return _Cursor(rowcount=1)
    media_storage.configure(lambda: _Conn(handler), True)
    try:
        assert media_storage.store_file(img, outputs, replace_existing=True) is True
        assert writes == [b"image-data-A"]
    finally:
        media_storage.configure(lambda: None, False)


@pytest.mark.no_postgres_fixture
def test_cleanup_skips_rejected_posts_referenced_by_trend_gen_or_publish_logs(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    deleted_post_ids = []

    def handler(sql, params):
        if "SELECT image_path,status FROM posts" in sql:
            return _Cursor(rows=[])
        if "SELECT image_path,status FROM suggested_posts" in sql:
            return _Cursor(rows=[])
        if "FROM reel_suggestions" in sql:
            return _Cursor(rows=[])
        if "FROM trend_post_generation" in sql:
            return _Cursor(rows=[{"post_id": 101}])
        if "FROM publish_logs" in sql:
            return _Cursor(rows=[{"post_id": 102}])
        if "SELECT id FROM posts WHERE lower(status)='rejected'" in sql:
            return _Cursor(rows=[{"id": 101}, {"id": 102}, {"id": 103}])
        if "DELETE FROM posts" in sql:
            deleted_post_ids.append(params[0])
            return _Cursor(rowcount=1)
        if "SELECT COUNT(*) AS cnt" in sql:
            return _Cursor(row={"cnt": 0})
        return _Cursor(rowcount=0)

    with patch.object(app, "OUTPUTS", outputs), \
         patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
         patch.object(app.media_storage, "enabled", return_value=False):
        result = app.cleanup_expired_media()

    assert deleted_post_ids == [103]
    assert result["rejected_posts_deleted"] == 1
