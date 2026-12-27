from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app


OWNER = "failed-reel-owner"
OTHER_OWNER = "different-reel-owner"


@pytest.fixture
def reel_api(monkeypatch, tmp_path):
    app.init_db()
    outputs = tmp_path / "outputs"
    reels_root = outputs / "reels"
    outputs.mkdir()
    monkeypatch.setattr(app, "OUTPUTS", outputs)
    monkeypatch.setattr(app, "REEL_OUTPUTS", reels_root)

    def client_for(user_id=OWNER):
        app.app.dependency_overrides[app.require_user] = lambda: {"user_id": user_id}
        return TestClient(app.app)

    yield client_for
    app.app.dependency_overrides.pop(app.require_user, None)


def insert_reel(owner=OWNER, status="failed", *, linked_post_id=None, created_at=None):
    timestamp = created_at or app.now().isoformat()
    with app.connect() as connection:
        row = connection.execute(
            """INSERT INTO reel_suggestions(
                   owner_user_id,topic_key,topic,status,linked_post_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?) RETURNING id""",
            (owner, f"topic-{owner}-{status}-{timestamp}-{id(timestamp)}", "Test Reel", status,
             linked_post_id, timestamp, timestamp),
        ).fetchone()
    return int(row["id"])


def create_media(owner, reel_id, filename="temporary.mp4"):
    folder = app._reel_folder(owner, reel_id)
    folder.mkdir(parents=True)
    media_file = folder / filename
    media_file.write_bytes(b"test reel media")
    stored, errors = app.media_storage.sync_tree(folder, app.OUTPUTS, replace_existing=True)
    assert stored == 1
    assert errors == []
    return media_file, app.media_storage._key(media_file, app.OUTPUTS)


def reel_exists(reel_id):
    with app.connect() as connection:
        return connection.execute(
            "SELECT id FROM reel_suggestions WHERE id=?", (reel_id,)
        ).fetchone() is not None


def blob_exists(key):
    with app.connect() as connection:
        return connection.execute(
            "SELECT key FROM media_blobs WHERE key=?", (key,)
        ).fetchone() is not None


def test_individual_failed_reel_deletion_removes_record_and_media(reel_api):
    reel_id = insert_reel()
    media_file, media_key = create_media(OWNER, reel_id)

    response = reel_api().delete(f"/api/reel-suggestions/{reel_id}")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert not reel_exists(reel_id)
    assert not media_file.exists()
    assert not blob_exists(media_key)


def test_clear_all_failed_reels_preserves_other_owners_and_linked_reels(reel_api):
    failed_ids = [insert_reel(), insert_reel()]
    failed_media = [create_media(OWNER, reel_id) for reel_id in failed_ids]
    linked_id = insert_reel(linked_post_id=987654)
    linked_media = create_media(OWNER, linked_id)
    other_id = insert_reel(owner=OTHER_OWNER)
    other_media = create_media(OTHER_OWNER, other_id)
    # Failed Reels do not consume the daily completed/active Reel target.
    assert app._reels_created_today(OWNER) == 0

    response = reel_api().delete("/api/reel-suggestions/failed")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "deleted": 2}
    assert app._reels_created_today(OWNER) == 0
    for reel_id, (media_file, media_key) in zip(failed_ids, failed_media):
        assert not reel_exists(reel_id)
        assert not media_file.exists()
        assert not blob_exists(media_key)
    assert reel_exists(linked_id)
    assert linked_media[0].exists()
    assert blob_exists(linked_media[1])
    assert reel_exists(other_id)
    assert other_media[0].exists()
    assert blob_exists(other_media[1])


@pytest.mark.parametrize("status", ["published", "approved", "pending_approval", "ready_for_review", "scheduled"])
def test_individual_delete_rejects_non_failed_reels(reel_api, status):
    reel_id = insert_reel(status=status)
    media_file, media_key = create_media(OWNER, reel_id)

    response = reel_api().delete(f"/api/reel-suggestions/{reel_id}")

    assert response.status_code == 409
    assert reel_exists(reel_id)
    assert media_file.exists()
    assert blob_exists(media_key)


def test_individual_delete_rejects_failed_reel_with_linked_post(reel_api):
    reel_id = insert_reel(linked_post_id=987655)
    media_file, media_key = create_media(OWNER, reel_id)

    response = reel_api().delete(f"/api/reel-suggestions/{reel_id}")

    assert response.status_code == 409
    assert reel_exists(reel_id)
    assert media_file.exists()
    assert blob_exists(media_key)


def test_deleting_todays_failed_reel_does_not_restore_daily_quota(reel_api):
    today_reel_ids = [insert_reel() for _ in range(3)]
    assert app._reels_created_today(OWNER) == 3

    response = reel_api().delete(f"/api/reel-suggestions/{today_reel_ids[0]}")

    assert response.status_code == 200
    assert app._reels_created_today(OWNER) == 3


def test_media_storage_failure_keeps_database_record_and_local_media(reel_api):
    reel_id = insert_reel()
    media_file, media_key = create_media(OWNER, reel_id)

    with patch.object(app.media_storage, "delete_tree", side_effect=OSError("storage unavailable")):
        response = reel_api().delete(f"/api/reel-suggestions/{reel_id}")

    assert response.status_code == 503
    assert reel_exists(reel_id)
    assert media_file.exists()
    assert blob_exists(media_key)


def test_bulk_media_storage_failure_keeps_all_records_and_media(reel_api):
    reel_ids = [insert_reel(), insert_reel()]
    media = [create_media(OWNER, reel_id) for reel_id in reel_ids]

    with patch.object(app.media_storage, "delete_trees", side_effect=OSError("storage unavailable")):
        response = reel_api().delete("/api/reel-suggestions/failed")

    assert response.status_code == 503
    for reel_id, (media_file, media_key) in zip(reel_ids, media):
        assert reel_exists(reel_id)
        assert media_file.exists()
        assert blob_exists(media_key)

