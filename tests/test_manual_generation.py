from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

import app


@pytest.mark.no_postgres_fixture
def test_manual_post_generation_checks_quota_and_storage_before_starting():
    user = {"user_id": "manual-test-owner"}
    with patch.object(app, "daily_image_generation_status", return_value={"configured": True, "remaining": 0}), \
         patch.object(app.shutil, "disk_usage") as disk, \
         patch.object(app.threading, "Thread") as thread:
        with pytest.raises(HTTPException) as error:
            app.generate_extra_post(user)
        assert error.value.status_code == 429
        disk.assert_not_called()
        thread.assert_not_called()

    with patch.object(app, "daily_image_generation_status", return_value={"configured": True, "remaining": 1}), \
         patch.object(app.shutil, "disk_usage", return_value=Mock(free=1)), \
         patch.object(app.threading, "Thread") as thread:
        with pytest.raises(HTTPException) as error:
            app.generate_extra_post(user)
        assert error.value.status_code == 507
        thread.assert_not_called()


@pytest.mark.no_postgres_fixture
def test_manual_post_generation_rejects_duplicate_owner_request():
    user = {"user_id": "manual-test-duplicate"}
    app._manual_post_jobs.discard(user["user_id"])
    try:
        with patch.object(app, "daily_image_generation_status", return_value={"configured": True, "remaining": 1}), \
             patch.object(app.shutil, "disk_usage", return_value=Mock(free=10**12)), \
             patch.object(app.threading, "Thread"):
            result = app.generate_extra_post(user)
            assert result["started"] is True
            with pytest.raises(HTTPException) as error:
                app.generate_extra_post(user)
            assert error.value.status_code == 409
    finally:
        app._manual_post_jobs.discard(user["user_id"])


@pytest.mark.no_postgres_fixture
def test_manual_reel_generation_uses_reel_workflow_only():
    user = {"user_id": "manual-test-reel"}
    with patch.object(app, "_reels_created_today", return_value=0), \
         patch.object(app, "_reel_generation_status", return_value=(True, "ready")), \
         patch.object(app, "_reel_topic_exists", return_value=False), \
         patch.object(app, "_create_reel_prompt", return_value=42) as create, \
         patch.object(app, "_start_reel_worker", return_value=True) as start, \
         patch.object(app, "generate_extra_post_worker") as post_worker:
        result = app.start_reel_suggestion({"topic": "Manual test topic"}, user)

    assert result["id"] == 42
    create.assert_called_once()
    start.assert_called_once()
    post_worker.assert_not_called()


@pytest.mark.no_postgres_fixture
def test_startup_scheduler_keeps_publishing_without_generation_jobs():
    scheduled = []

    class Scheduler:
        running = False

        def add_job(self, callback, trigger, **kwargs):
            scheduled.append((getattr(callback, "__name__", getattr(callback, "_mock_name", "mock")), kwargs.get("id")))

        def start(self):
            self.running = True

    scheduler = Scheduler()
    with patch.object(app, "init_db"), patch.object(app, "cleanup_expired_media", return_value={"blobs_deleted": 0, "files_deleted": 0}), \
         patch.object(app, "scheduler", scheduler), patch.object(app, "SCHEDULER_ENABLED", True), \
         patch.object(app, "threading") as threading:
        app.startup()

    assert scheduler.running
    assert {job_id for _, job_id in scheduled} >= {"publisher", "approved_post_scheduler", "reel_worker_recovery"}
    assert not any(name in {"autopilot", "generate_daily_reel_suggestions", "recover_technology_generation"}
                   or "generation" in str(job_id) for name, job_id in scheduled)
    thread_names = {call.kwargs["name"] for call in threading.Thread.call_args_list}
    assert thread_names == {"startup_publish_recovery", "startup_reel_recovery"}
