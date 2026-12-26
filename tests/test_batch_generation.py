from unittest.mock import patch

import pytest
from fastapi import HTTPException

import app


class _Cursor:
    def __init__(self, *, row=None, rows=None, rowcount=1):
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
def test_post_batch_generates_all_ten_pending_approval_posts():
    owner = "batch-post-owner-10"
    app._manual_post_batches.pop(owner, None)
    trends = [
        {"id": i, "topic": f"Tech Story {i}", "source": "Test", "summary": f"Summary {i}", "url": f"https://example.com/{i}"}
        for i in range(1, 13)
    ]
    inserted_posts = []

    def handler(sql, params):
        if "SELECT image_path" in sql:
            return _Cursor(rows=[])
        if "FROM trends" in sql:
            return _Cursor(rows=trends)
        if "SELECT topic,image_path FROM posts" in sql:
            return _Cursor(rows=[])
        if "INSERT INTO posts" in sql:
            inserted_posts.append(params)
            return _Cursor(row={"id": len(inserted_posts)}, rowcount=1)
        return _Cursor(rowcount=1)

    with patch.object(app, "acquire_process_lock", return_value=True), \
         patch.object(app, "release_process_lock"), \
         patch.object(app, "discover_and_store"), \
         patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
         patch.object(app, "filter_software_it_topics", side_effect=lambda rows: rows), \
         patch.object(app, "diversify_topics", side_effect=lambda rows, limit=150: rows), \
         patch.object(app, "valid_article_url", return_value=True), \
         patch.object(app, "claim_trend_generation", return_value=True), \
         patch.object(app, "finish_trend_generation"), \
         patch.object(app, "daily_image_generation_status", return_value={"configured": True, "remaining": 15}), \
         patch.object(app, "generate_draft_assets", side_effect=lambda topic, *a, **kw: {
             "caption": f"Caption for {topic}",
             "hashtags": ["Tech"],
             "image_path": f"/tmp/{topic.replace(' ', '_')}.png",
         }), \
         patch.object(app, "log"):
        app.generate_extra_post_worker(owner, target=10)

    assert len(inserted_posts) == 10
    assert all(params[6] == "pending_approval" for params in inserted_posts)
    snapshot = app._post_batch_snapshot(owner)
    assert snapshot["status"] == "completed"
    assert snapshot["completed"] == 10
    assert snapshot["failed"] == 0
    assert len(snapshot["items"]) == 10
    assert all(item["status"] == "pending_approval" for item in snapshot["items"])
    app._manual_post_batches.pop(owner, None)


@pytest.mark.no_postgres_fixture
def test_post_batch_retry_skips_already_created_and_handles_failures():
    owner = "batch-post-partial"
    app._manual_post_batches.pop(owner, None)
    trends = [
        {"id": i, "topic": f"Retry Story {i}", "source": "Test", "summary": f"S{i}", "url": f"https://example.com/r/{i}"}
        for i in range(1, 7)
    ]
    existing_today = [{"image_path": f"ok-{i}.png"} for i in range(7)]
    existing_all = [{"topic": f"Existing {i}", "image_path": f"ok-{i}.png"} for i in range(7)]
    inserted_posts = []
    attempts = {"Retry Story 1": 0}

    def fake_draft(topic, *a, **kw):
        if topic == "Retry Story 1":
            attempts[topic] += 1
            if attempts[topic] == 1:
                raise TimeoutError("temporary request timeout")
        if topic == "Retry Story 2":
            err = RuntimeError("permanent HTTP 403 forbidden")
            err.permanent = True
            raise err
        return {"caption": f"Cap {topic}", "hashtags": ["Tech"], "image_path": f"/tmp/{topic}.png"}

    def handler(sql, params):
        if "SELECT image_path" in sql:
            return _Cursor(rows=existing_today)
        if "FROM trends" in sql:
            return _Cursor(rows=trends)
        if "SELECT topic,image_path FROM posts" in sql:
            return _Cursor(rows=existing_all)
        if "INSERT INTO posts" in sql:
            inserted_posts.append(params)
            return _Cursor(row={"id": len(inserted_posts)}, rowcount=1)
        return _Cursor(rowcount=1)

    with patch.object(app, "acquire_process_lock", return_value=True), \
         patch.object(app, "release_process_lock"), \
         patch.object(app, "discover_and_store"), \
         patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
         patch.object(app, "filter_software_it_topics", side_effect=lambda rows: rows), \
         patch.object(app, "diversify_topics", side_effect=lambda rows, limit=150: rows), \
         patch.object(app, "valid_article_url", return_value=True), \
         patch.object(app, "_post_image_is_valid", return_value=True), \
         patch.object(app, "claim_trend_generation", return_value=True), \
         patch.object(app, "finish_trend_generation"), \
         patch.object(app, "daily_image_generation_status", return_value={"configured": True, "remaining": 10}), \
         patch.object(app, "generate_draft_assets", side_effect=fake_draft), \
         patch.object(app.time, "sleep"), \
         patch.object(app, "log"):
        app.generate_extra_post_worker(owner, target=10)

    # Story 1 succeeded after retry; Story 2 hit permanent error and stopped batch cleanly.
    assert attempts["Retry Story 1"] == 2
    assert len(inserted_posts) == 1
    snapshot = app._post_batch_snapshot(owner)
    assert snapshot["existing_before"] == 7
    assert snapshot["completed"] == 1
    assert snapshot["failed"] == 1
    assert snapshot["status"] == "partial"
    assert snapshot["items"][0]["status"] == "pending_approval"
    assert snapshot["items"][1]["status"] == "failed"
    app._manual_post_batches.pop(owner, None)


@pytest.mark.no_postgres_fixture
def test_reel_batch_queues_three_reels_and_rejects_duplicate_active_batch():
    owner = "batch-reel-owner"
    app._manual_reel_batch_active.discard(owner)
    app._manual_reel_batches.pop(owner, None)
    trends = [
        {"id": i, "topic": f"Reel Tech {i}", "summary": f"Summary {i}", "url": f"https://example.com/reel/{i}"}
        for i in range(1, 6)
    ]
    created_ids = []

    def fake_create(user_id, trend):
        rid = 100 + len(created_ids)
        created_ids.append(rid)
        return rid

    def handler(sql, params):
        if "FROM reel_suggestions" in sql:
            return _Cursor(rows=[])
        if "FROM trends" in sql:
            return _Cursor(rows=trends)
        return _Cursor(rowcount=1)

    user = {"user_id": owner}
    try:
        with patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
             patch.object(app, "connect", side_effect=lambda: _Conn(handler)), \
             patch.object(app, "filter_software_it_topics", side_effect=lambda rows: rows), \
             patch.object(app, "diversify_topics", side_effect=lambda rows, limit=100: rows), \
             patch.object(app, "valid_article_url", return_value=True), \
             patch.object(app, "_reel_topic_exists", return_value=False), \
             patch.object(app, "_reels_created_today", side_effect=lambda uid: len(created_ids)), \
             patch.object(app, "_create_reel_prompt", side_effect=fake_create), \
             patch.object(app.threading, "Thread") as thread_cls:
            result = app.start_reel_suggestion({}, user)
            assert result["started"] is True
            assert result["count"] == 3
            assert result["ids"] == [100, 101, 102]
            assert result["batch"]["status"] == "running"
            assert len(result["batch"]["items"]) == 3
            thread_cls.assert_called_once()

            with pytest.raises(HTTPException) as err:
                app.start_reel_suggestion({}, user)
            assert err.value.status_code == 409
    finally:
        app._manual_reel_batch_active.discard(owner)
        app._manual_reel_batches.pop(owner, None)


@pytest.mark.no_postgres_fixture
def test_batch_status_snapshots_are_owner_isolated():
    app._manual_post_batches["owner-a"] = {"status": "completed", "completed": 10, "failed": 0, "total": 10, "items": []}
    app._manual_reel_batches["owner-a"] = {"status": "running", "completed": 1, "failed": 0, "total": 3, "items": []}
    try:
        assert app._post_batch_snapshot("owner-a")["completed"] == 10
        assert app._post_batch_snapshot("owner-b")["status"] == "idle"
        assert app._reel_batch_snapshot("owner-a")["completed"] == 1
        assert app._reel_batch_snapshot("owner-b")["status"] == "idle"
    finally:
        app._manual_post_batches.pop("owner-a", None)
        app._manual_reel_batches.pop("owner-a", None)
