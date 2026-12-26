from contextlib import contextmanager
import sqlite3

import pytest

import media_storage


@pytest.fixture
def blob_store(tmp_path):
    database = tmp_path / "media-test.db"

    @contextmanager
    def connect():
        connection = sqlite3.connect(database)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    with connect() as connection:
        connection.execute(
            "CREATE TABLE media_blobs(key TEXT PRIMARY KEY, content BLOB NOT NULL, updated_at TEXT NOT NULL)"
        )
    media_storage.configure(connect, True)
    yield tmp_path / "outputs", connect
    media_storage.configure(lambda: None, False)


def test_media_survives_local_cache_loss(blob_store):
    root, _ = blob_store
    path = root / "post.jpg"
    path.parent.mkdir()
    path.write_bytes(b"jpeg bytes")

    assert media_storage.store_file(path, root)
    path.unlink()

    assert media_storage.ensure_local(path, root)
    assert path.read_bytes() == b"jpeg bytes"


def test_existing_database_blob_is_not_replaced_during_migration(blob_store):
    root, connect = blob_store
    path = root / "post.png"
    path.parent.mkdir()
    path.write_bytes(b"new local bytes")
    with connect() as connection:
        connection.execute(
            "INSERT INTO media_blobs(key,content,updated_at) VALUES(?,?,?)",
            ("post.png", b"durable bytes", "2026-01-01T00:00:00+00:00"),
        )

    assert not media_storage.store_file(path, root)
    path.unlink()
    assert media_storage.ensure_local(path, root)
    assert path.read_bytes() == b"durable bytes"


def test_sync_tree_and_delete_tree(blob_store):
    root, connect = blob_store
    folder = root / "reels" / "owner" / "4"
    folder.mkdir(parents=True)
    (folder / "final.mp4").write_bytes(b"video")
    (folder / "thumbnail.jpg").write_bytes(b"thumbnail")

    stored, errors = media_storage.sync_tree(root / "reels", root)
    assert (stored, errors) == (2, [])
    media_storage.delete_tree(folder, root)
    with connect() as connection:
        assert connection.execute("SELECT count(*) FROM media_blobs").fetchone()[0] == 0


def test_media_key_rejects_paths_outside_output_root(tmp_path):
    with pytest.raises(ValueError):
        media_storage._key(tmp_path.parent / "outside.jpg", tmp_path)


def test_delete_keys_removes_only_exact_blob_keys(blob_store):
    root, connect = blob_store
    for name in ("reels/owner/4/final.mp4", "reels/owner/4/final.mp4.tmp"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        assert media_storage.store_file(path, root)

    assert media_storage.delete_keys(["reels/owner/4/final.mp4"]) == 1
    with connect() as connection:
        keys = [row[0] for row in connection.execute("SELECT key FROM media_blobs")]
    assert keys == ["reels/owner/4/final.mp4.tmp"]
